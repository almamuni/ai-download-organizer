"""
AI Download Organizer Engine (v2.0)
Watches one or more folders recursively and automatically organizes files
with Gemini AI, strict rule enforcement, duplicate detection, smart rename,
sensitive auto-vault, custom natural-language rules, and SQLite search/undo history.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import io
import json
import logging
import mimetypes
import os
import queue
import re
import shutil
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Optional

from dotenv import load_dotenv
from google import genai
from google.genai import types
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from organizer_db import OrganizerDB, compute_sha256

# Supported file extensions by top-level bucket
IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".avif", ".heic", ".heif", ".svg", ".ico"
}
VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv", ".flv", ".m4v", ".mpeg", ".mpg", ".3gp"
}
AUDIO_EXTENSIONS = {
    ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac", ".wma", ".opus"
}
DOCUMENT_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv", ".md", ".rtf", ".epub", ".json", ".xml"
}
ARCHIVE_EXTENSIONS = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso"
}
SOFTWARE_EXTENSIONS = {
    ".exe", ".msi", ".apk", ".msix", ".dmg", ".deb", ".appimage", ".bat", ".ps1", ".sh"
}
DESIGN_EXTENSIONS = {
    ".psd", ".psb", ".ai", ".eps", ".fig", ".xd", ".blend", ".sketch", ".cdr", ".indd", ".aep", ".prproj", ".xcf", ".kra"
}
CODE_EXTENSIONS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".htm", ".css", ".scss", ".sql",
    ".java", ".cpp", ".c", ".cs", ".go", ".rs", ".php", ".rb", ".swift", ".kt", ".yaml", ".yml", ".toml"
}

ALL_BUCKETS = ("Images", "Videos", "Audio", "Documents", "Archives", "Software", "Design", "Code")
SYSTEM_MANAGED_ROOTS = ALL_BUCKETS + ("Projects", "Private", "Duplicates", "Archive")

TEXT_DOCUMENT_EXTENSIONS = {".txt", ".csv", ".md", ".json", ".xml", ".rtf"}
GEMINI_NATIVE_IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".avif", ".heic", ".heif"
}
CLEANUP_EXTENSIONS = {".exe", ".msi", ".msix", ".zip", ".rar", ".7z", ".tmp"}

TEMP_EXTENSIONS = {
    ".crdownload", ".part", ".tmp", ".download", ".opdownload", ".partial"
}
IGNORED_FILENAMES = {
    "desktop.ini", "thumbs.db", ".ds_store"
}

MIME_FALLBACKS = {
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".flv": "video/x-flv",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
    ".wma": "audio/x-ms-wma",
    ".pdf": "application/pdf",
}

INLINE_SIZE_LIMIT_BYTES = 15 * 1024 * 1024  # 15 MB


def setup_logging(log_file: Path) -> logging.Logger:
    logger = logging.getLogger("ai_organizer")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if sys.stdout is not None:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

    log_file.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger


def get_media_type(path: Path) -> Optional[str]:
    if path.name.lower() in IGNORED_FILENAMES:
        return None
    ext = path.suffix.lower()
    if ext in TEMP_EXTENSIONS:
        return None
    if ext in IMAGE_EXTENSIONS:
        return "Images"
    if ext in VIDEO_EXTENSIONS:
        return "Videos"
    if ext in AUDIO_EXTENSIONS:
        return "Audio"
    if ext in DOCUMENT_EXTENSIONS:
        return "Documents"
    if ext in ARCHIVE_EXTENSIONS:
        return "Archives"
    if ext in SOFTWARE_EXTENSIONS:
        return "Software"
    if ext in DESIGN_EXTENSIONS:
        return "Design"
    if ext in CODE_EXTENSIONS:
        return "Code"
    return None


def get_mime_type(path: Path, media_type: str) -> str:
    ext = path.suffix.lower()
    if ext in MIME_FALLBACKS:
        return MIME_FALLBACKS[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed:
        return guessed
    defaults = {
        "Images": "image/jpeg",
        "Videos": "video/mp4",
        "Audio": "audio/mpeg",
        "Documents": "application/pdf",
    }
    return defaults.get(media_type, "application/octet-stream")


def sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned or cleaned.lower() in ("unsorted", "uncategorized"):
        return "General"
    result = cleaned[:40].strip(" .")
    return "General" if (not result or result.lower() in ("unsorted", "uncategorized")) else result


def sanitize_filename_stem(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name or "")
    cleaned = re.sub(r"\s+", "-", cleaned).strip(" .-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    return cleaned[:60].strip(" .-")


def wait_until_file_ready(
    path: Path,
    timeout: float = 120.0,
    stable_seconds: float = 0.7,
    stop_event: Optional[threading.Event] = None,
) -> bool:
    """Wait until a file finishes downloading and is no longer locked.
    Fast-path: if the file hasn't been modified for >= 2s and is readable, return immediately (0s wait).
    """
    if stop_event is not None and stop_event.is_set():
        return False
    if not path.exists():
        return False

    try:
        st = path.stat()
        if st.st_size > 0 and (time.time() - st.st_mtime) >= 2.0:
            with open(path, "rb"):
                pass
            return True
    except OSError:
        pass

    start = time.time()
    last_size = -1
    stable_since: Optional[float] = None
    check_interval = 0.25

    while time.time() - start < timeout:
        if stop_event is not None and stop_event.is_set():
            return False
        if not path.exists():
            return False
        try:
            current_size = path.stat().st_size
        except OSError:
            time.sleep(check_interval)
            continue

        if current_size > 0 and current_size == last_size:
            if stable_since is None:
                stable_since = time.time()
            elif time.time() - stable_since >= stable_seconds:
                try:
                    with open(path, "rb"):
                        pass
                    return True
                except OSError:
                    pass
        else:
            last_size = current_size
            stable_since = None

        time.sleep(check_interval)

    return False


def prepare_fast_image_bytes(file_path: Path, mime_type: str) -> tuple[bytes, str]:
    """Resize large images in memory to max 512px JPEG (~25KB) for 5x faster Gemini upload."""
    try:
        from PIL import Image

        with Image.open(file_path) as img:
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((512, 512))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=75, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        return file_path.read_bytes(), mime_type


def get_unique_destination(dest_dir: Path, filename: str) -> Path:
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate

    stem = Path(filename).stem
    suffix = Path(filename).suffix
    counter = 1
    while True:
        candidate = dest_dir / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def parse_ignore_patterns(raw: str) -> tuple[set[str], set[str]]:
    """Parse comma-separated ignore list into (extensions, folder_or_name_tokens)."""
    exts: set[str] = set()
    names: set[str] = set()
    for part in (raw or "").split(","):
        tok = part.strip().lower()
        if not tok:
            continue
        if tok.startswith("."):
            exts.add(tok)
        else:
            names.add(tok)
    return exts, names


def send_to_recycle_bin(path: Path) -> bool:
    """Safely send a file to the Windows Recycle Bin using SHFileOperationW."""
    if os.name != "nt" or not path.exists():
        return False

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", wintypes.LPVOID),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_ALLOWUNDO = 0x0040
    FOF_NOCONFIRMATION = 0x0010
    FOF_SILENT = 0x0004

    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = str(path) + "\0\0"
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
    res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return res == 0 and not op.fAnyOperationsAborted


def scan_old_cleanup_candidates(watch_dirs: list[Path], older_than_days: int = 30) -> list[dict]:
    """Find old installers/archives older than N days for optional Recycle Bin cleanup."""
    cutoff = time.time() - (older_than_days * 86400)
    results: list[dict] = []
    for root in watch_dirs:
        if not root.exists():
            continue
        try:
            for item in root.rglob("*"):
                if not item.is_file():
                    continue
                if item.suffix.lower() not in CLEANUP_EXTENSIONS:
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                if st.st_mtime <= cutoff:
                    results.append({"path": item, "size": st.st_size, "mtime": st.st_mtime})
        except OSError:
            continue
    results.sort(key=lambda r: r["size"], reverse=True)
    return results


def archive_cold_files(watch_dirs: list[Path], older_than_days: int = 60, logger: Optional[logging.Logger] = None) -> int:
    """Move files untouched for N+ days into <watch_dir>/Archive/<Year>/<Bucket>/."""
    cutoff = time.time() - (older_than_days * 86400)
    moved_count = 0
    for root in watch_dirs:
        if not root.exists():
            continue
        root_resolved = root.resolve()
        try:
            candidates = list(root.rglob("*"))
        except OSError:
            continue
        for item in candidates:
            if not item.is_file():
                continue
            try:
                rel = item.resolve().relative_to(root_resolved)
            except (OSError, ValueError):
                continue
            if rel.parts and rel.parts[0] in ("Archive", "Private"):
                continue
            media_type = get_media_type(item)
            if not media_type:
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            if st.st_mtime > cutoff:
                continue
            year = str(datetime.datetime.fromtimestamp(st.st_mtime).year)
            dest_dir = root / "Archive" / year / media_type
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = get_unique_destination(dest_dir, item.name)
            try:
                shutil.move(str(item), str(dest_path))
                moved_count += 1
                if logger:
                    logger.info("[ARCHIVE] Moved cold file '%s' -> 'Archive/%s/%s/%s'", rel, year, media_type, dest_path.name)
            except OSError:
                pass
    return moved_count


class GeminiOrganizer:
    def __init__(
        self,
        api_key: str,
        model: str,
        watch_dir: Path,
        output_dir: Path,
        max_video_upload_mb: int,
        dry_run: bool,
        logger: logging.Logger,
        *,
        db: Optional[OrganizerDB] = None,
        organize_mode: str = "type",
        smart_rename: bool = False,
        detect_duplicates: bool = True,
        sensitive_vault: bool = True,
        offline_fallback: bool = True,
        ignore_patterns: str = "",
        custom_rules: str = "",
        enabled_buckets: Optional[dict[str, bool]] = None,
        fresh_categories: bool = False,
        on_move_callback: Optional[Callable[[str, str], None]] = None,
        stop_event: Optional[threading.Event] = None,
        pause_event: Optional[threading.Event] = None,
    ) -> None:
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.watch_dir = watch_dir
        self.output_dir = output_dir
        self.max_video_upload_bytes = max_video_upload_mb * 1024 * 1024
        self.dry_run = dry_run
        self.logger = logger
        self.db = db
        self.organize_mode = organize_mode if organize_mode in ("type", "project") else "type"
        self.smart_rename = smart_rename
        self.detect_duplicates = detect_duplicates
        self.sensitive_vault = sensitive_vault
        self.offline_fallback = offline_fallback
        self.ignore_exts, self.ignore_names = parse_ignore_patterns(ignore_patterns)
        self.custom_rules = (custom_rules or "").strip()
        self.enabled_buckets = (
            {b: bool(enabled_buckets.get(b, True)) for b in ALL_BUCKETS}
            if isinstance(enabled_buckets, dict)
            else {b: True for b in ALL_BUCKETS}
        )
        self.fresh_categories = fresh_categories
        self._session_categories: dict[str, set[str]] = {}
        self._cat_lock = threading.Lock()
        self.on_move_callback = on_move_callback
        self.stop_event = stop_event
        self.pause_event = pause_event
        self._move_lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._rate_limit_until = 0.0

    def _wait_if_paused(self) -> bool:
        """Block cleanly while pause_event is set; return False if stop_event is triggered."""
        while self.pause_event is not None and self.pause_event.is_set():
            if self._is_stopped():
                return False
            time.sleep(0.25)
        return not self._is_stopped()

    def is_bucket_enabled(self, media_type: str) -> bool:
        return bool(self.enabled_buckets.get(media_type, True))

    def is_ignored(self, file_path: Path) -> bool:
        if file_path.suffix.lower() in self.ignore_exts:
            return True
        if self.ignore_names:
            try:
                rel = file_path.resolve().relative_to(self.watch_dir.resolve())
                for part in rel.parts:
                    if part.lower() in self.ignore_names:
                        return True
            except (OSError, ValueError):
                pass
        return False

    def list_existing_categories(self, media_type: str) -> list[str]:
        if self.fresh_categories:
            with self._cat_lock:
                return sorted(self._session_categories.get(media_type, set()))
        base = self.output_dir / media_type
        if not base.exists():
            return []
        return sorted(
            [
                p.name
                for p in base.iterdir()
                if p.is_dir()
                and not p.name.startswith(".")
                and p.name not in ("Projects", "Unsorted", "Uncategorized")
            ]
        )

    def _register_session_category(self, media_type: str, folder_name: str) -> None:
        if self.fresh_categories and folder_name not in ("Unsorted", "Uncategorized"):
            with self._cat_lock:
                self._session_categories.setdefault(media_type, set()).add(folder_name)

    def list_existing_projects(self, media_type: str) -> list[str]:
        base = self.output_dir / media_type / "Projects"
        if not base.exists():
            return []
        return sorted(
            [p.name for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")]
        )

    def build_prompt(
        self,
        media_type: str,
        filename: str,
        existing_categories: list[str],
        existing_projects: list[str],
        metadata_only: bool = False,
        text_preview: Optional[str] = None,
    ) -> str:
        existing_cat_str = ", ".join(existing_categories) if existing_categories else "None yet"
        existing_proj_str = ", ".join(existing_projects) if existing_projects else "None yet"
        examples_by_bucket = {
            "Images": "Wallpapers, Memes, Screenshots, Documents, Receipts, Nature, People, Food, Anime, UI Design, Products",
            "Videos": "Tutorials, Gaming, Music Videos, Clips, Social Media, Movies, Education, Vlogs",
            "Audio": "Music, Podcasts, Voice Notes, Sound Effects, Audiobooks, Tutorials, Clips",
            "Documents": "Invoices, Books, Notes, Reports, Resume, Forms, Spreadsheets, Presentations, Guides",
            "Archives": "Projects, Software, Assets, Backups, Templates, Datasets, Documents",
            "Software": "Utilities, Browsers, Drivers, Games, Dev Tools, Media Apps, Scripts, Android Apps",
            "Design": "Logos, Banners, Thumbnails, 3D Models, UI Kits, Print, Motion Graphics",
            "Code": "Python, Web, Scripts, Database, Config, Projects, Snippets",
        }
        examples = examples_by_bucket.get(media_type, "General, Work, Personal, Media")
        item_label = media_type.rstrip("s").lower() if media_type in ("Images", "Videos", "Documents", "Archives") else media_type.lower()

        if text_preview is not None:
            source_hint = (
                f"Analyze this {item_label} file (filename: '{filename}') based on its text preview below:\n"
                f"---\n{text_preview}\n---"
            )
        elif metadata_only:
            source_hint = f"Classify this {item_label} file based on its filename: '{filename}'."
        else:
            source_hint = (
                f"Analyze this {item_label} carefully (original filename: '{filename}') and assign it to the best folder inside {media_type}/."
            )

        if self.organize_mode == "project":
            mode_instruction = (
                f"Organization Mode: SMART PROJECT & CATEGORY MODE (strictly inside {media_type}/ — flat 1-level folder, NO 'Projects' subfolder).\n"
                f"Existing {media_type} folders: [{existing_cat_str}]\n"
                'If this file clearly belongs to a specific multi-file project, brand, campaign, client work, or series '
                '(e.g. "Brand Design", "Brand Intro", "YouTube Thumbnails", "Blender 3D"), use that project name directly as "category"! '
                'If it is just a regular standalone file (e.g. a random meme, wallpaper, cat photo, song), use a normal category like Nature, Memes, Wallpapers, Tutorials.'
            )
        else:
            mode_instruction = (
                f"Organization Mode: STANDARD CATEGORY MODE inside {media_type}/.\n"
                f"Existing {media_type} categories: [{existing_cat_str}]"
            )

        custom_block = ""
        if self.custom_rules:
            custom_block = f"\nUser's Custom Rules (HIGHEST PRIORITY — follow these whenever applicable):\n{self.custom_rules}\n"

        rename_instruction = (
            '5. Also provide "suggested_name": a clean, descriptive 2-5 word kebab-case filename stem (no extension, ASCII letters/digits/hyphens only), e.g. "butterfly-on-flower".\n'
            if self.smart_rename
            else '5. Set "suggested_name" to "".\n'
        )

        sensitive_instruction = (
            '6. Set "is_sensitive": true ONLY if the file clearly contains private/sensitive personal records (NID, passport, bank statement, password list, credit card, private tax/legal ID); otherwise false.\n'
            if self.sensitive_vault
            else '6. Set "is_sensitive": false.\n'
        )

        return (
            f"{source_hint}\n\n"
            f"{mode_instruction}\n"
            f"{custom_block}\n"
            "Rules:\n"
            "1. If an existing folder/project is a good match, REUSE that exact name.\n"
            "2. Otherwise, invent a clean, broad, reusable 1-2 word English folder name in Title Case "
            f"(for example: {examples}).\n"
            '3. NEVER use "Unsorted" or "Uncategorized" as a category name — always choose a meaningful category.\n'
            '4. Provide "tags": a list of 3-5 short searchable keywords describing the file (for semantic search).\n'
            f"{rename_instruction}"
            f"{sensitive_instruction}"
            "7. Respond ONLY with valid JSON in this exact format:\n"
            '{"category": "Folder Name", "is_project": false, "project_name": "", "reason": "Brief 1-sentence reason", "tags": ["tag1", "tag2", "tag3"], "suggested_name": "", "is_sensitive": false}'
        )

    def is_in_valid_organized_location(self, file_path: Path, media_type: str) -> bool:
        """
        Valid organized locations (always flat 1-level, never mixed across types):
          1. <output_dir>/<media_type>/<CategoryOrProject>/<filename> (EXCLUDING Unsorted/Uncategorized!)
          2. <output_dir>/(Private|Duplicates|Archive)/...
        """
        try:
            rel = file_path.resolve().relative_to(self.output_dir.resolve())
        except ValueError:
            return False
        if not rel.parts:
            return False
        top = rel.parts[0]
        if top in ("Private", "Duplicates", "Archive"):
            return True
        if len(rel.parts) == 3 and top == media_type:
            if rel.parts[1].lower() in ("unsorted", "uncategorized"):
                return False
            return True
        return False

    def is_rule_break_subfolder(self, file_path: Path, media_type: str) -> bool:
        try:
            rel = file_path.resolve().relative_to(self.watch_dir.resolve())
        except ValueError:
            return False
        if len(rel.parts) <= 1:
            return False
        return not self.is_in_valid_organized_location(file_path, media_type)

    def cleanup_empty_rule_break_dirs(self, start_dir: Path) -> None:
        watch_resolved = self.watch_dir.resolve()
        output_resolved = self.output_dir.resolve()
        protected = {watch_resolved, output_resolved} | {
            (output_resolved / root).resolve() for root in SYSTEM_MANAGED_ROOTS
        }

        current = start_dir.resolve()
        while current != watch_resolved and watch_resolved in current.parents:
            if current in protected:
                break
            try:
                if any(current.iterdir()):
                    break
                current.rmdir()
                self.logger.info("Removed empty rule-break folder: %s", current.relative_to(watch_resolved))
                current = current.parent
            except OSError:
                break

    def _sleep_interruptible(self, seconds: float) -> bool:
        """Sleep up to `seconds`, pausing cleanly if pause_event is set, returning False if stop_event is set."""
        remaining = max(0.0, seconds)
        while remaining > 0:
            if self._is_stopped():
                return False
            if self.pause_event is not None and self.pause_event.is_set():
                time.sleep(0.25)
                continue
            step = min(0.5, remaining)
            time.sleep(step)
            remaining -= step
        return not self._is_stopped()

    @staticmethod
    def _parse_retry_delay(error_msg: str) -> Optional[float]:
        m = re.search(r"retry in (\d+(?:\.\d+)?)s", error_msg, re.IGNORECASE)
        if m:
            return float(m.group(1))
        m2 = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", error_msg, re.IGNORECASE)
        if m2:
            return float(m2.group(1))
        return None

    def _generate_with_retry(self, contents, config, max_attempts: int = 6):
        last_exc: Optional[Exception] = None
        for attempt in range(1, max_attempts + 1):
            # Respect any shared Free-Tier cooldown triggered by another parallel worker
            with self._rate_lock:
                wait_global = self._rate_limit_until - time.time()
            if wait_global > 0:
                if not self._sleep_interruptible(wait_global):
                    raise InterruptedError("Organizer paused during rate-limit cooldown.")

            if self._is_stopped():
                raise InterruptedError("Organizer paused.")

            try:
                return self.client.models.generate_content(
                    model=self.model,
                    contents=contents,
                    config=config,
                )
            except Exception as exc:
                last_exc = exc
                msg = str(exc)
                is_rate_limit = ("429" in msg) or ("RESOURCE_EXHAUSTED" in msg)
                is_busy = ("503" in msg) or ("UNAVAILABLE" in msg)
                if (is_rate_limit or is_busy) and attempt < max_attempts:
                    parsed_delay = self._parse_retry_delay(msg)
                    if is_rate_limit:
                        wait_sec = min(75.0, (parsed_delay + 2.0) if parsed_delay else (attempt * 15.0))
                        with self._rate_lock:
                            self._rate_limit_until = max(self._rate_limit_until, time.time() + wait_sec)
                        self.logger.warning(
                            "Free-Tier rate limit reached (attempt %d/%d). Pausing workers %.0fs then retrying...",
                            attempt,
                            max_attempts,
                            wait_sec,
                        )
                    else:
                        wait_sec = min(30.0, attempt * 6.0)
                        self.logger.warning(
                            "Gemini temporarily busy (attempt %d/%d). Retrying in %.0fs...",
                            attempt,
                            max_attempts,
                            wait_sec,
                        )
                    if not self._sleep_interruptible(wait_sec):
                        raise InterruptedError("Organizer paused during retry wait.")
                    continue
                raise
        raise last_exc  # pragma: no cover

    def classify_file(self, file_path: Path, media_type: str) -> dict:
        existing_categories = self.list_existing_categories(media_type)
        existing_projects = self.list_existing_projects(media_type)
        file_size = file_path.stat().st_size
        ext = file_path.suffix.lower()
        mime_type = get_mime_type(file_path, media_type)

        uploaded_file = None
        try:
            config = types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
                max_output_tokens=180,
            )

            filename_only = (
                media_type in ("Archives", "Software", "Design")
                or (media_type == "Images" and ext not in GEMINI_NATIVE_IMAGE_EXTENSIONS)
                or (media_type == "Documents" and ext != ".pdf" and ext not in TEXT_DOCUMENT_EXTENSIONS)
                or (media_type in ("Videos", "Audio") and file_size > self.max_video_upload_bytes)
                or (media_type == "Documents" and ext == ".pdf" and file_size > INLINE_SIZE_LIMIT_BYTES)
            )

            if (media_type == "Documents" and ext in TEXT_DOCUMENT_EXTENSIONS) or media_type == "Code":
                try:
                    preview = file_path.read_text(encoding="utf-8", errors="replace")[:4000]
                except OSError:
                    preview = ""
                prompt = self.build_prompt(
                    media_type,
                    file_path.name,
                    existing_categories,
                    existing_projects,
                    metadata_only=not bool(preview.strip()),
                    text_preview=preview if preview.strip() else None,
                )
                response = self._generate_with_retry(prompt, config)
            elif filename_only:
                prompt = self.build_prompt(
                    media_type, file_path.name, existing_categories, existing_projects, metadata_only=True
                )
                response = self._generate_with_retry(prompt, config)
            elif media_type == "Images":
                # Fast in-memory 512px JPEG resize (~25KB) for ultra-fast classification
                prompt = self.build_prompt(
                    media_type, file_path.name, existing_categories, existing_projects, metadata_only=False
                )
                img_bytes, img_mime = prepare_fast_image_bytes(file_path, mime_type)
                media_part = types.Part.from_bytes(data=img_bytes, mime_type=img_mime)
                response = self._generate_with_retry([media_part, prompt], config)
            elif file_size <= INLINE_SIZE_LIMIT_BYTES:
                prompt = self.build_prompt(
                    media_type, file_path.name, existing_categories, existing_projects, metadata_only=False
                )
                file_bytes = file_path.read_bytes()
                media_part = types.Part.from_bytes(data=file_bytes, mime_type=mime_type)
                response = self._generate_with_retry([media_part, prompt], config)
            else:
                prompt = self.build_prompt(
                    media_type, file_path.name, existing_categories, existing_projects, metadata_only=False
                )
                self.logger.info("Uploading %s (%.1f MB) to Gemini...", file_path.name, file_size / (1024 * 1024))
                uploaded_file = self.client.files.upload(
                    file=str(file_path),
                    config=types.UploadFileConfig(mime_type=mime_type),
                )

                wait_start = time.time()
                while uploaded_file.state and uploaded_file.state.name == "PROCESSING":
                    if self._is_stopped():
                        raise InterruptedError("Organizer paused during upload processing.")
                    if time.time() - wait_start > 180:
                        raise TimeoutError("Timed out waiting for Gemini to process uploaded media.")
                    time.sleep(2)
                    uploaded_file = self.client.files.get(name=uploaded_file.name)

                if uploaded_file.state and uploaded_file.state.name == "FAILED":
                    raise RuntimeError("Gemini failed to process the uploaded file.")

                response = self._generate_with_retry([uploaded_file, prompt], config)

            raw_text = (response.text or "").strip()
            data = json.loads(raw_text)
            raw_tags = data.get("tags", [])
            tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
            is_proj = bool(data.get("is_project", False)) and self.organize_mode == "project"
            proj_name = sanitize_folder_name(str(data.get("project_name", ""))) if is_proj and str(data.get("project_name", "")).strip() else ""
            return {
                "category": sanitize_folder_name(data.get("category", "Uncategorized")),
                "is_project": is_proj and bool(proj_name),
                "project_name": proj_name,
                "reason": str(data.get("reason", "")).strip(),
                "tags": tags,
                "suggested_name": sanitize_filename_stem(str(data.get("suggested_name", ""))),
                "is_sensitive": bool(data.get("is_sensitive", False)) and self.sensitive_vault,
            }

        finally:
            if uploaded_file and getattr(uploaded_file, "name", None):
                try:
                    self.client.files.delete(name=uploaded_file.name)
                except Exception:
                    pass

    def _is_stopped(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    def process_file(self, file_path: Path, notify: bool = True, force: bool = False) -> bool:
        if not self._wait_if_paused():
            return False
        if force:
            if not file_path.exists():
                return
            rel_path = Path(file_path.name)
            try:
                rel_path = file_path.resolve().relative_to(self.watch_dir.resolve())
            except (OSError, ValueError):
                rel_path = file_path
        else:
            try:
                rel_path = file_path.resolve().relative_to(self.watch_dir.resolve())
            except (OSError, ValueError):
                return

        if self.is_ignored(file_path):
            return

        media_type = get_media_type(file_path)
        if not media_type or not self.is_bucket_enabled(media_type):
            return

        if not force and self.is_in_valid_organized_location(file_path, media_type):
            return

        is_rule_break = (not force) and self.is_rule_break_subfolder(file_path, media_type)
        if force:
            self.logger.info("[RE-ORGANIZE] Processing %s file: %s", media_type, rel_path)
        elif is_rule_break:
            self.logger.info("[RULE BREAK] Detected %s file outside allowed folders: %s", media_type, rel_path)
        else:
            self.logger.info("Detected %s file: %s", media_type, rel_path)

        if not wait_until_file_ready(file_path, stop_event=self.stop_event):
            if not self._is_stopped():
                self.logger.warning("Skipped (file disappeared or still locked): %s", rel_path)
            return

        if self._is_stopped():
            return

        try:
            file_size = file_path.stat().st_size
        except OSError:
            return

        # Duplicate detection (SHA-256) before spending an API call (never matching itself!)
        file_hash = ""
        if self.detect_duplicates and self.db is not None and file_size <= 250 * 1024 * 1024:
            try:
                file_hash = compute_sha256(file_path)
                existing = self.db.find_existing_by_hash(file_hash, exclude_path=file_path)
                if existing is not None:
                    if self._is_stopped():
                        return
                    dest_dir = self.output_dir / "Duplicates" / media_type
                    original_parent = file_path.parent
                    with self._move_lock:
                        if not file_path.exists():
                            return
                        dest_path = get_unique_destination(dest_dir, file_path.name)
                        if not self.dry_run:
                            dest_dir.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(file_path), str(dest_path))
                    if not self.dry_run:
                        self.db.record_move(
                            original_path=file_path,
                            dest_path=dest_path,
                            bucket="Duplicates",
                            category=media_type,
                            reason=f"Duplicate of {existing['filename']}",
                            tags=["duplicate", media_type.lower()],
                            sha256=file_hash,
                            file_size=file_size,
                            is_duplicate=True,
                        )
                        if is_rule_break:
                            self.cleanup_empty_rule_break_dirs(original_parent)
                    self.logger.info(
                        "[DUPLICATE] Moved '%s' -> 'Duplicates/%s/%s' (matches '%s')",
                        rel_path,
                        media_type,
                        dest_path.name,
                        existing["filename"],
                    )
                    if notify and self.on_move_callback:
                        self.on_move_callback(f"Duplicate: {file_path.name}", f"Moved to Duplicates/{media_type}")
                    return
            except OSError:
                pass

        # AI Classification (with optional Offline Fallback)
        is_sensitive = False
        is_project = False
        project_name = ""
        tags: list[str] = []
        suggested_name = ""
        try:
            result = self.classify_file(file_path, media_type)
            category = result["category"]
            is_project = result.get("is_project", False)
            project_name = result.get("project_name", "")
            reason = result["reason"]
            tags = result["tags"]
            suggested_name = result["suggested_name"]
            is_sensitive = result["is_sensitive"]
        except InterruptedError:
            return
        except Exception as exc:
            if self._is_stopped():
                return
            if self.offline_fallback:
                self.logger.warning("AI unavailable for %s (%s). Using Offline Fallback (General).", rel_path, exc)
                category = "General"
                reason = "Offline fallback (AI temporarily unavailable)"
                tags = ["offline", media_type.lower()]
            else:
                self.logger.error("AI classification failed for %s: %s", rel_path, exc)
                return

        if is_sensitive:
            target_bucket = "Private"
            target_category = "Sensitive"
            dest_dir = self.output_dir / "Private" / "Sensitive"
            display_folder = "Private/Sensitive"
        else:
            folder_name = project_name if (is_project and project_name) else category
            self._register_session_category(media_type, folder_name)
            target_bucket = media_type
            target_category = folder_name
            dest_dir = self.output_dir / media_type / folder_name
            display_folder = f"{media_type}/{folder_name}"

        # Optional AI Smart Rename
        target_filename = file_path.name
        if self.smart_rename and suggested_name:
            target_filename = f"{suggested_name}{file_path.suffix.lower()}"

        dest_path = get_unique_destination(dest_dir, target_filename)
        original_parent = file_path.parent

        if self.dry_run:
            self.logger.info(
                "[DRY RUN] Would move '%s' -> '%s/%s' (%s)",
                rel_path,
                display_folder,
                dest_path.name,
                reason,
            )
            return

        if not self._wait_if_paused():
            return False

        try:
            with self._move_lock:
                if self._is_stopped() or not file_path.exists():
                    return False
                # If force re-organizing and file is already in the exact target folder (without rename), skip move
                if force and file_path.parent.resolve() == dest_dir.resolve() and file_path.name == target_filename:
                    self.logger.info("[RE-ORGANIZE] Kept '%s' in '%s' (already best match)", file_path.name, display_folder)
                    return
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest_path = get_unique_destination(dest_dir, target_filename)
                shutil.move(str(file_path), str(dest_path))

            if self.db is not None:
                self.db.record_move(
                    original_path=file_path,
                    dest_path=dest_path,
                    bucket=target_bucket,
                    category=target_category,
                    reason=reason,
                    tags=tags,
                    sha256=file_hash,
                    file_size=file_size,
                    is_sensitive=is_sensitive,
                    is_duplicate=False,
                )

            prefix = ""
            if is_sensitive:
                prefix += "[PRIVATE VAULT] "
            if is_rule_break:
                prefix += "[RULE BREAK FIXED] "
            self.logger.info(
                "%sMoved '%s' -> '%s/%s' | Reason: %s",
                prefix,
                rel_path,
                display_folder,
                dest_path.name,
                reason,
            )
            if is_rule_break:
                self.cleanup_empty_rule_break_dirs(original_parent)

            if notify and self.on_move_callback:
                self.on_move_callback(
                    f"Organized: {dest_path.name}",
                    f"→ {display_folder}",
                )
            return True
        except Exception as exc:
            self.logger.error("Failed to move %s: %s", rel_path, exc)
            return False


class DownloadEventHandler(FileSystemEventHandler):
    def __init__(self, file_queue: queue.Queue, organizer: GeminiOrganizer) -> None:
        super().__init__()
        self.file_queue = file_queue
        self.organizer = organizer
        self.watch_dir = organizer.watch_dir.resolve()
        self._recent: dict[Path, float] = {}
        self._lock = threading.Lock()

    def _enqueue_if_media(self, raw_path: str, notify: bool = True) -> None:
        path = Path(raw_path)
        try:
            if path.is_dir():
                return
            resolved = path.resolve()
            resolved.relative_to(self.watch_dir)
        except (OSError, ValueError):
            return

        if self.organizer.is_ignored(path):
            return

        media_type = get_media_type(path)
        if not media_type or not self.organizer.is_bucket_enabled(media_type):
            return

        if self.organizer.is_in_valid_organized_location(path, media_type):
            return

        now = time.time()
        with self._lock:
            last_seen = self._recent.get(resolved, 0.0)
            if now - last_seen < 5.0:
                return
            self._recent[resolved] = now
            if len(self._recent) > 500:
                self._recent = {k: v for k, v in self._recent.items() if now - v < 60.0}

        self.file_queue.put((path, notify))

    def _scan_directory(self, raw_dir: str) -> None:
        dir_path = Path(raw_dir)
        time.sleep(0.3)
        try:
            if not dir_path.exists() or not dir_path.is_dir():
                return
            for item in dir_path.rglob("*"):
                if item.is_file():
                    self._enqueue_if_media(str(item), notify=False)
        except OSError:
            pass

    def on_created(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            threading.Thread(target=self._scan_directory, args=(event.src_path,), daemon=True).start()
        else:
            self._enqueue_if_media(event.src_path, notify=True)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue_if_media(event.src_path, notify=True)

    def on_moved(self, event: FileSystemEvent) -> None:
        if hasattr(event, "dest_path"):
            if event.is_directory:
                threading.Thread(target=self._scan_directory, args=(event.dest_path,), daemon=True).start()
            else:
                self._enqueue_if_media(event.dest_path, notify=True)


def worker_loop(
    file_queue: queue.Queue,
    organizer: GeminiOrganizer,
    stop_event: threading.Event,
    pause_event: Optional[threading.Event] = None,
) -> None:
    wait = 0.5
    while not stop_event.is_set():
        if pause_event is not None and pause_event.is_set():
            time.sleep(0.25)
            continue
        try:
            item = file_queue.get(timeout=wait)
        except queue.Empty:
            continue
        try:
            item = file_queue.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            if isinstance(item, tuple):
                if len(item) == 3:
                    file_path, notify, force = item
                else:
                    file_path, notify = item
                    force = False
            else:
                file_path, notify, force = item, True, False
            organizer.process_file(file_path, notify=notify, force=force)
        finally:
            file_queue.task_done()


def acquire_single_instance_mutex(name: str = "Global\\AIDownloadOrganizerMutex"):
    """Ensure only one instance of the organizer runs at a time on Windows."""
    if os.name != "nt":
        return True
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, name)
    if kernel32.GetLastError() == 183:
        if handle:
            kernel32.CloseHandle(handle)
        return None
    return handle


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Automatically organize downloaded files using Gemini AI."
    )
    parser.add_argument("--sort-existing", action="store_true", help="Sort existing files on startup.")
    parser.add_argument("--dry-run", action="store_true", help="Preview moves without moving files.")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    load_dotenv(base_dir / ".env")

    logger = setup_logging(base_dir / "organizer.log")

    mutex_handle = acquire_single_instance_mutex()
    if mutex_handle is None:
        logger.info("AI Download Organizer is already running. Exiting duplicate instance.")
        return 0

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_api_key_here":
        logger.error("GEMINI_API_KEY is missing! Please add it to .env.")
        return 1

    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    watch_env = os.getenv("WATCH_FOLDER", "").strip()
    watch_dir = Path(watch_env).expanduser() if watch_env else (Path.home() / "Downloads")
    output_env = os.getenv("OUTPUT_FOLDER", "").strip()
    output_dir = Path(output_env).expanduser() if output_env else watch_dir

    try:
        max_video_mb = int(os.getenv("MAX_VIDEO_UPLOAD_MB", "100").strip())
    except ValueError:
        max_video_mb = 100

    if not watch_dir.exists():
        logger.error("Watch folder does not exist: %s", watch_dir)
        return 1

    db = OrganizerDB(base_dir / "organizer.db")
    organizer = GeminiOrganizer(
        api_key=api_key,
        model=model,
        watch_dir=watch_dir,
        output_dir=output_dir,
        max_video_upload_mb=max_video_mb,
        dry_run=args.dry_run,
        logger=logger,
        db=db,
    )

    file_queue: queue.Queue[Path] = queue.Queue()
    stop_event = threading.Event()
    worker = threading.Thread(target=worker_loop, args=(file_queue, organizer, stop_event), daemon=True)
    worker.start()

    logger.info("=" * 60)
    logger.info("AI Download Organizer v2.0 started! (All File Types + Strict Rules: ON)")
    logger.info("Buckets         : %s", ", ".join(ALL_BUCKETS))
    logger.info("Watching folder : %s (recursive)", watch_dir)
    logger.info("Gemini model    : %s", model)
    logger.info("=" * 60)

    event_handler = DownloadEventHandler(file_queue, organizer)

    def sweep_rule_breakers() -> None:
        try:
            for item in watch_dir.rglob("*"):
                if item.is_file():
                    event_handler._enqueue_if_media(str(item))
        except OSError:
            pass

    if args.sort_existing:
        sweep_rule_breakers()

    observer = Observer()
    observer.schedule(event_handler, str(watch_dir), recursive=True)
    observer.start()

    last_sweep = time.time() - 27.0
    try:
        while True:
            time.sleep(2.0)  # Reduced wake-ups from 1s to 2s
            if time.time() - last_sweep >= 30.0:
                last_sweep = time.time()
                sweep_rule_breakers()
    except KeyboardInterrupt:
        logger.info("Stopping AI Download Organizer...")
    finally:
        observer.stop()
        observer.join()
        stop_event.set()
        worker.join(timeout=5.0)
        logger.info("Stopped cleanly.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
