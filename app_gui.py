"""
AI Download Organizer v2.1.0 — Modern Desktop App
Runs a lightweight localhost HTTP API + modern dark HTML/CSS/JS Dashboard
opened in a chromeless native Windows App Window (Edge/Chrome --app mode),
with a persistent System Tray icon and native Windows Toast Notifications.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import hashlib
import io
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional

import pystray
from google import genai
from watchdog.observers import Observer

from app_config import (
    APP_NAME,
    APP_VERSION,
    DEFAULT_MODEL,
    create_app_icon_image,
    get_appdata_dir,
    get_db_path,
    get_default_downloads_dir,
    get_log_path,
    load_config,
    save_config,
    set_auto_start,
)
from organizer import (
    ALL_BUCKETS,
    DownloadEventHandler,
    GeminiOrganizer,
    acquire_single_instance_mutex,
    archive_cold_files,
    get_media_type,
    get_unique_destination,
    scan_old_cleanup_candidates,
    send_to_recycle_bin,
    setup_logging,
    worker_loop,
)
from organizer_db import OrganizerDB


def format_bytes(num_bytes: int) -> str:
    """Fast byte formatter with minimal allocations."""
    val = float(max(0, num_bytes))
    if val < 1024.0:
        return f"{int(val)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        val /= 1024.0
        if val < 1024.0:
            return f"{val:.1f} {unit}"
    return f"{val:.1f} PB"


def get_ui_html_path() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidate = Path(sys._MEIPASS) / "ui" / "dashboard.html"
        if candidate.exists():
            return candidate
    return Path(__file__).resolve().parent / "ui" / "dashboard.html"


def focus_existing_dashboard_window() -> bool:
    """If the Dashboard window is already open, restore (if minimized) and bring it to the front."""
    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    found_hwnd = None

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum_cb(hwnd, _lparam):
        nonlocal found_hwnd
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        if title.startswith(APP_NAME) and "Setup" not in title:
            found_hwnd = hwnd
            return False
        return True

    user32.EnumWindows(enum_cb, 0)
    if found_hwnd:
        SW_RESTORE = 9
        if user32.IsIconic(found_hwnd):
            user32.ShowWindow(found_hwnd, SW_RESTORE)
        user32.BringWindowToTop(found_hwnd)
        user32.SetForegroundWindow(found_hwnd)
        return True
    return False


def close_existing_dashboard_windows() -> None:
    """Close any open 'AI Download Organizer' dashboard windows when quitting from System Tray."""
    if os.name != "nt":
        return
    user32 = ctypes.windll.user32
    WM_CLOSE = 0x0010

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        if title.startswith(APP_NAME) and "Setup" not in title:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        return True

    user32.EnumWindows(enum_cb, 0)


def find_app_browser() -> Optional[Path]:
    """Find Microsoft Edge or Google Chrome for chromeless native --app window."""
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def pick_folder_dialog(title: str = "Select Folder to Watch & Organize") -> str:
    """Open a native Windows folder picker dialog (topmost)."""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askdirectory(title=title, parent=root)
    root.destroy()
    return str(Path(chosen)) if chosen else ""


def save_json_dialog(default_name: str = "ai-organizer-profile.json") -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.asksaveasfilename(
        title="Export Settings Profile",
        initialfile=default_name,
        defaultextension=".json",
        filetypes=[("JSON Profile", "*.json")],
        parent=root,
    )
    root.destroy()
    return chosen or ""


def open_json_dialog() -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askopenfilename(
        title="Import Settings Profile",
        filetypes=[("JSON Profile", "*.json")],
        parent=root,
    )
    root.destroy()
    return chosen or ""


def hash_pin(pin: str) -> str:
    return hashlib.sha256(f"ai-organizer-vault::{pin.strip()}".encode("utf-8")).hexdigest()


def set_folder_hidden_windows(folder: Path, hidden: bool) -> bool:
    if os.name != "nt" or not folder.exists():
        return False
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    args = ["attrib", "+h", "+s", str(folder)] if hidden else ["attrib", "-h", "-s", str(folder)]
    res = subprocess.run(args, capture_output=True, creationflags=creationflags)
    return res.returncode == 0


class MultiFolderController:
    def __init__(self, logger, db: OrganizerDB) -> None:
        self.logger = logger
        self.db = db
        self.observers: list[Observer] = []
        self.worker_threads: list[threading.Thread] = []
        self.file_queues: list[queue.Queue[Path]] = []
        self.master_queues: list[queue.Queue] = []
        self.master_busy = False
        self.master_stats_lock = threading.Lock()
        self.master_stats: dict = {
            "active": False,
            "folder": "",
            "total_folders": 0,
            "total_files": 0,
            "completed_files": 0,
            "in_progress": 0,
            "started_at": 0.0,
            "eta_seconds": 0,
            "removed_empty": 0,
            "done": False,
        }
        self.handlers_and_dirs: list[tuple[DownloadEventHandler, Path]] = []
        self.sweep_thread: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.running = False
        self.paused = False
        self.on_notify_callback: Optional[Callable[[str, str, str], None]] = None
        self.watch_dirs: list[Path] = []
        self._lock = threading.Lock()

    def is_actively_running(self) -> bool:
        return self.running and not self.paused

    def pause(self) -> None:
        with self._lock:
            if self.running and not self.paused:
                self.pause_event.set()
                self.paused = True
                self.logger.info("Organizer paused (all queued tasks preserved — click Resume to continue).")

    def resume(self) -> None:
        with self._lock:
            if self.running and self.paused:
                self.pause_event.clear()
                self.paused = False
                self.logger.info("Organizer resumed from where it left off.")

    def start(
        self,
        config: dict,
        on_move_callback: Optional[Callable[[str, str], None]] = None,
        on_notify_callback: Optional[Callable[[str, str, str], None]] = None,
    ) -> tuple[bool, str]:
        with self._lock:
            self.stop_locked()
            self.on_notify_callback = on_notify_callback

            api_key = str(config.get("api_key", "")).strip()
            if not api_key:
                return False, "Gemini API Key is missing."

            raw_folders = config.get("watch_folders") or [config.get("watch_folder", str(get_default_downloads_dir()))]
            valid_dirs: list[Path] = []
            seen: set[Path] = set()
            for f in raw_folders:
                p = Path(str(f).strip()).expanduser()
                if p.exists() and p.is_dir():
                    rp = p.resolve()
                    if rp not in seen:
                        seen.add(rp)
                        valid_dirs.append(p)

            if not valid_dirs:
                return False, "No valid watched folders exist."

            model = str(config.get("model", DEFAULT_MODEL)).strip() or DEFAULT_MODEL
            try:
                max_mb = int(config.get("max_video_upload_mb", 100))
            except (TypeError, ValueError):
                max_mb = 100

            self.watch_dirs = valid_dirs
            self.stop_event = threading.Event()
            self.pause_event = threading.Event()
            self.paused = False
            self.handlers_and_dirs = []
            handlers_and_dirs = self.handlers_and_dirs

            out_str = str(config.get("output_folder", "")).strip()
            custom_output = Path(out_str).expanduser() if out_str else None
            if custom_output is not None:
                custom_output.mkdir(parents=True, exist_ok=True)

            speed_map = {"eco": 2, "balanced": 4, "turbo": 6}
            worker_count = speed_map.get(str(config.get("speed_mode", "turbo")).lower(), 6)

            for wdir in valid_dirs:
                fqueue: queue.Queue = queue.Queue()
                self.file_queues.append(fqueue)
                organizer = GeminiOrganizer(
                    api_key=api_key,
                    model=model,
                    watch_dir=wdir,
                    output_dir=custom_output or wdir,
                    max_video_upload_mb=max_mb,
                    dry_run=False,
                    logger=self.logger,
                    db=self.db,
                    organize_mode=str(config.get("organize_mode", "type")),
                    smart_rename=bool(config.get("smart_rename", False)),
                    detect_duplicates=bool(config.get("detect_duplicates", True)),
                    sensitive_vault=bool(config.get("sensitive_vault", True)),
                    offline_fallback=bool(config.get("offline_fallback", True)),
                    ignore_patterns=str(config.get("ignore_patterns", "")),
                    custom_rules=str(config.get("custom_rules", "")),
                    enabled_buckets=config.get("enabled_buckets"),
                    on_move_callback=on_move_callback,
                    stop_event=self.stop_event,
                    pause_event=self.pause_event,
                )
                handler = DownloadEventHandler(fqueue, organizer)
                handlers_and_dirs.append((handler, wdir))

                for _ in range(worker_count):
                    worker = threading.Thread(
                        target=worker_loop,
                        args=(fqueue, organizer, self.stop_event, self.pause_event),
                        daemon=True,
                    )
                    worker.start()
                    self.worker_threads.append(worker)

                obs = Observer()
                obs.schedule(handler, str(wdir), recursive=True)
                obs.start()
                self.observers.append(obs)

            def sweep_loop() -> None:
                if self.stop_event.wait(2.0):
                    return
                while not self.stop_event.is_set():
                    if not self.pause_event.is_set():
                        for handler, wdir in handlers_and_dirs:
                            if self.stop_event.is_set() or self.pause_event.is_set():
                                break
                            try:
                                for item in wdir.rglob("*"):
                                    if self.stop_event.is_set() or self.pause_event.is_set():
                                        break
                                    if item.is_file():
                                        handler._enqueue_if_media(str(item), notify=False)
                            except OSError:
                                pass
                    self.stop_event.wait(30.0)  # Reduced frequency from 10s to 30s

            self.sweep_thread = threading.Thread(target=sweep_loop, daemon=True)
            self.sweep_thread.start()

            self.running = True
            self.logger.info("=" * 60)
            self.logger.info("%s v%s started! (Mode: %s)", APP_NAME, APP_VERSION, config.get("organize_mode", "type"))
            self.logger.info("Buckets         : %s", ", ".join(ALL_BUCKETS))
            for d in valid_dirs:
                self.logger.info("Watching folder : %s (recursive)", d)
            self.logger.info("Gemini model    : %s", model)
            self.logger.info("=" * 60)
            return True, "Running"

    def stop_locked(self) -> None:
        for obs in self.observers:
            try:
                obs.stop()
                obs.join(timeout=2.5)
            except Exception:
                pass
        self.observers.clear()
        self.stop_event.set()
        self.pause_event.clear()
        self.paused = False
        for fq in self.file_queues + self.master_queues:
            while True:
                try:
                    fq.get_nowait()
                    fq.task_done()
                except queue.Empty:
                    break
        self.file_queues.clear()
        self.master_queues.clear()
        self.master_busy = False
        with self.master_stats_lock:
            self.master_stats["active"] = False
            self.master_stats["in_progress"] = 0
            self.master_stats["eta_seconds"] = 0
        for wt in self.worker_threads:
            wt.join(timeout=1.5)
        self.worker_threads.clear()
        if self.sweep_thread is not None:
            self.sweep_thread.join(timeout=1.0)
            self.sweep_thread = None
        if self.running:
            self.logger.info("Organizer paused/stopped.")
        self.running = False

    def trigger_scan_now(self) -> int:
        if not self.is_actively_running():
            return 0
        queued = 0
        touched_queues: list[queue.Queue] = []
        for handler, wdir in list(self.handlers_and_dirs):
            try:
                for item in wdir.rglob("*"):
                    if item.is_file():
                        before = handler.file_queue.qsize()
                        handler._enqueue_if_media(str(item), notify=False)
                        if handler.file_queue.qsize() > before:
                            queued += 1
                            if handler.file_queue not in touched_queues:
                                touched_queues.append(handler.file_queue)
            except OSError:
                pass
        if queued > 0 and self.on_notify_callback:
            def notify_when_scan_done() -> None:
                for q in touched_queues:
                    q.join()
                if not self.stop_event.is_set() and self.on_notify_callback:
                    self.on_notify_callback("✔ Done — Quick Scan", f"Finished organizing {queued} file(s).", "ok")
            threading.Thread(target=notify_when_scan_done, daemon=True).start()
        return queued

    def trigger_reorganize_folder(self, folder: Path, config: dict) -> int:
        """
        Organize all supported files strictly INSIDE the user-selected Master Folder
        (watch_dir = folder, output_dir = folder) — NEVER moving files to another drive or Downloads!
        """
        if not self.running or not folder.exists() or not folder.is_dir():
            return 0

        api_key = str(config.get("api_key", "")).strip()
        if not api_key:
            return 0

        model = str(config.get("model", DEFAULT_MODEL)).strip() or DEFAULT_MODEL
        try:
            max_mb = int(config.get("max_video_upload_mb", 100))
        except (TypeError, ValueError):
            max_mb = 100

        speed_map = {"eco": 2, "balanced": 4, "turbo": 6}
        worker_count = speed_map.get(str(config.get("speed_mode", "turbo")).lower(), 6)

        # Dedicated organizer pinned strictly to the selected Master Folder
        master_org = GeminiOrganizer(
            api_key=api_key,
            model=model,
            watch_dir=folder,
            output_dir=folder,
            max_video_upload_mb=max_mb,
            dry_run=False,
            logger=self.logger,
            db=self.db,
            organize_mode=str(config.get("organize_mode", "type")),
            smart_rename=bool(config.get("smart_rename", False)),
            detect_duplicates=bool(config.get("detect_duplicates", True)),
            sensitive_vault=bool(config.get("sensitive_vault", True)),
            offline_fallback=bool(config.get("offline_fallback", True)),
            ignore_patterns=str(config.get("ignore_patterns", "")),
            custom_rules=str(config.get("custom_rules", "")),
            enabled_buckets=config.get("enabled_buckets"),
            fresh_categories=True,
            on_move_callback=None,
            stop_event=self.stop_event,
            pause_event=self.pause_event,
        )

        batch_queue: queue.Queue = queue.Queue()
        self.master_queues.append(batch_queue)
        queued = 0
        skipped_already_organized = 0
        subfolder_count = 0
        try:
            for item in folder.rglob("*"):
                if item.is_dir():
                    subfolder_count += 1
                    continue
                if not item.is_file():
                    continue
                if master_org.is_ignored(item):
                    continue
                mtype = get_media_type(item)
                if not mtype or not master_org.is_bucket_enabled(mtype):
                    continue
                # Skip files already cleanly organized in <Bucket>/<Category>/,
                # while STILL detecting anything inside Unsorted/Uncategorized or unorganized folders!
                if master_org.is_in_valid_organized_location(item, mtype):
                    skipped_already_organized += 1
                    continue
                batch_queue.put((item, False, True))
                queued += 1
        except OSError:
            pass

        if skipped_already_organized > 0:
            self.logger.info(
                "[RE-ORGANIZE] Skipped %d already-organized file(s) inside '%s'.",
                skipped_already_organized,
                folder,
            )

        if queued == 0:
            return 0

        self.master_busy = True
        now_ts = time.time()
        # Smart initial ETA: ~1.5s/file for small batches (<=14), ~4.2s/file for large Free-Tier batches (15 RPM)
        init_per_file = 1.5 if queued <= 14 else 4.2
        with self.master_stats_lock:
            self.master_stats = {
                "active": True,
                "folder": str(folder),
                "total_folders": subfolder_count,
                "total_files": queued,
                "completed_files": 0,
                "in_progress": 0,
                "started_at": now_ts,
                "eta_seconds": int(max(2, round(queued * init_per_file))),
                "removed_empty": 0,
                "done": False,
            }

        self.logger.info(
            "[RE-ORGANIZE] Starting on Master Folder '%s' (%d folder(s), %d file(s), strictly inside this folder)",
            folder,
            subfolder_count,
            queued,
        )

        error_count = 0
        error_lock = threading.Lock()

        def batch_worker() -> None:
            nonlocal error_count
            while not self.stop_event.is_set():
                if self.pause_event.is_set():
                    time.sleep(0.25)
                    continue
                try:
                    item = batch_queue.get_nowait()
                except queue.Empty:
                    break
                with self.master_stats_lock:
                    self.master_stats["in_progress"] += 1
                try:
                    file_path, notify, force = item
                    ok_res = master_org.process_file(file_path, notify=notify, force=force)
                    if ok_res is False and not self.stop_event.is_set():
                        with error_lock:
                            error_count += 1
                except Exception:
                    with error_lock:
                        error_count += 1
                finally:
                    with self.master_stats_lock:
                        self.master_stats["in_progress"] = max(0, self.master_stats["in_progress"] - 1)
                        self.master_stats["completed_files"] += 1
                        done_cnt = self.master_stats["completed_files"]
                        total_cnt = self.master_stats["total_files"]
                        rem = max(0, total_cnt - done_cnt)
                        elapsed = max(0.5, time.time() - self.master_stats["started_at"])
                        rate = (elapsed / done_cnt) if done_cnt >= 3 else init_per_file
                        self.master_stats["eta_seconds"] = int(round(rem * rate))
                    batch_queue.task_done()

        for _ in range(min(worker_count, queued)):
            t = threading.Thread(target=batch_worker, daemon=True)
            t.start()
            self.worker_threads.append(t)

        # After all files in this Master Folder finish organizing, remove all empty subfolders bottom-up
        def cleanup_empty_after_batch() -> None:
            try:
                batch_queue.join()
                if self.stop_event.is_set():
                    return
                removed = 0
                folder_resolved = folder.resolve()
                try:
                    all_dirs = [p for p in folder.rglob("*") if p.is_dir()]
                    all_dirs.sort(key=lambda p: len(p.parts), reverse=True)
                    for d in all_dirs:
                        if d.resolve() == folder_resolved:
                            continue
                        try:
                            if not any(d.iterdir()):
                                d.rmdir()
                                removed += 1
                        except OSError:
                            pass
                except OSError:
                    pass
                if removed > 0:
                    self.logger.info(
                        "[RE-ORGANIZE] Complete! Automatically removed %d empty subfolder(s) inside '%s'.",
                        removed,
                        folder,
                    )
                else:
                    self.logger.info("[RE-ORGANIZE] Complete on '%s' (no empty folders left).", folder)
                with self.master_stats_lock:
                    self.master_stats["removed_empty"] = removed
                    self.master_stats["done"] = True
                if self.on_notify_callback:
                    if error_count > 0:
                        self.on_notify_callback(
                            "✖ Completed with Errors",
                            f"{folder.name}: {queued - error_count} organized, {error_count} failed. Check logs.",
                            "error",
                        )
                    else:
                        extra = f" • {removed} empty folders removed" if removed > 0 else ""
                        self.on_notify_callback(
                            "✔ Done — Folder Organized!",
                            f"{folder.name}: {queued} file(s) organized{extra}.",
                            "ok",
                        )
            finally:
                if batch_queue in self.master_queues:
                    self.master_queues.remove(batch_queue)
                if not any(q.unfinished_tasks > 0 for q in self.master_queues):
                    self.master_busy = False
                    with self.master_stats_lock:
                        self.master_stats["active"] = False
                        self.master_stats["in_progress"] = 0
                        self.master_stats["eta_seconds"] = 0

        threading.Thread(target=cleanup_empty_after_batch, daemon=True).start()

        return queued

    def get_master_progress(self) -> dict:
        with self.master_stats_lock:
            return dict(self.master_stats)

    def get_busy_state(self) -> dict:
        master_rem = sum(max(0, q.unfinished_tasks) for q in list(self.master_queues))
        scan_rem = sum(max(0, q.unfinished_tasks) for q in list(self.file_queues))
        return {
            "master": bool(self.master_busy or master_rem > 0),
            "master_remaining": master_rem,
            "scan": scan_rem > 0,
            "scan_remaining": scan_rem,
        }

    def stop(self) -> None:
        with self._lock:
            self.stop_locked()


class ModernOrganizerApp:
    def __init__(self, start_minimized: bool = False) -> None:
        self.log_path = get_log_path()
        self.logger = setup_logging(self.log_path)
        self.db = OrganizerDB(get_db_path())
        self.config = load_config()
        self.controller = MultiFolderController(self.logger, self.db)
        self.start_minimized = start_minimized
        self.tray_icon: Optional[pystray.Icon] = None
        self.server: Optional[ThreadingHTTPServer] = None
        self.port = 0
        self.stop_app_event = threading.Event()
        self.show_signal_file = get_appdata_dir() / ".show_window"
        self.cleanup_candidates: list[dict] = []
        self._window_lock = threading.Lock()
        self._last_window_launch = 0.0
        self._notify_seq = 0
        self.last_notification: Optional[dict] = None
        self.ui_html = get_ui_html_path().read_text(encoding="utf-8")
        self._ui_html_etag = hashlib.sha256(self.ui_html.encode()).hexdigest()[:16]
        ico_buf = io.BytesIO()
        create_app_icon_image(64).save(ico_buf, format="ICO", sizes=[(64, 64), (32, 32), (16, 16)])
        self.favicon_bytes = ico_buf.getvalue()
        self._state_etag = ""
        self._last_log_mtime = 0

        self._start_http_server()

        if self.config.get("api_key", "").strip():
            self.controller.start(
                self.config,
                on_move_callback=self._on_file_moved,
                on_notify_callback=self._on_task_notify,
            )

    def _on_file_moved(self, title: str, message: str) -> None:
        if self.config.get("toast_notifications", True) and self.tray_icon is not None:
            try:
                self.tray_icon.notify(message, title)
            except Exception:
                pass

    def _on_task_notify(self, title: str, message: str, level: str = "ok") -> None:
        self._notify_seq += 1
        self.last_notification = {
            "id": self._notify_seq,
            "title": title,
            "message": message,
            "level": level,
        }
        if self.tray_icon is not None:
            try:
                self.tray_icon.notify(message, title)
            except Exception:
                pass

    def _start_http_server(self) -> None:
        app_ref = self

        class APIHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return  # Silence HTTP access logs

            def _send_json(self, data: dict, status: int = 200) -> None:
                payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)

            def _read_json(self) -> dict:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                try:
                    return json.loads(raw.decode("utf-8"))
                except Exception:
                    return {}

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/favicon.ico":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/x-icon")
                    self.send_header("Content-Length", str(len(app_ref.favicon_bytes)))
                    self.end_headers()
                    self.wfile.write(app_ref.favicon_bytes)
                    return

                if parsed.path in ("/", "/index.html"):
                    if_none_match = self.headers.get("If-None-Match")
                    if if_none_match == app_ref._ui_html_etag:
                        self.send_response(304)
                        self.end_headers()
                        return
                    html_bytes = app_ref.ui_html.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_bytes)))
                    self.send_header("ETag", app_ref._ui_html_etag)
                    self.end_headers()
                    self.wfile.write(html_bytes)
                    return

                if parsed.path == "/api/state":
                    # ETag support for zero-flicker polling
                    if_none_match = self.headers.get("If-None-Match")
                    current_etag = app_ref._compute_state_etag()
                    if if_none_match == current_etag:
                        self.send_response(304)
                        self.end_headers()
                        return

                    stats = app_ref.db.get_stats()
                    stats["total_bytes_fmt"] = format_bytes(stats["total_bytes"])
                    logs: list[str] = []
                    if app_ref.log_path.exists():
                        try:
                            log_mtime = app_ref.log_path.stat().st_mtime
                            if log_mtime > app_ref._last_log_mtime:
                                app_ref._last_log_mtime = log_mtime
                                logs = app_ref.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-120:]
                        except OSError:
                            pass
                    payload = {
                        "version": APP_VERSION,
                        "running": app_ref.controller.is_actively_running(),
                        "paused": app_ref.controller.paused,
                        "busy": app_ref.controller.get_busy_state(),
                        "master_progress": app_ref.controller.get_master_progress(),
                        "last_notification": app_ref.last_notification,
                        "stats": stats,
                        "logs": logs,
                        "etag": current_etag,
                    }
                    self._send_json(payload)
                    return

                if parsed.path == "/api/config":
                    self._send_json(app_ref.config)
                    return

                if parsed.path == "/api/search":
                    qs = urllib.parse.parse_qs(parsed.query)
                    q = qs.get("q", [""])[0]
                    rows = app_ref.db.search(q, limit=120)
                    for r in rows:
                        r["time_str"] = datetime.datetime.fromtimestamp(r["timestamp"]).strftime("%b %d %H:%M")
                    self._send_json({"items": rows})
                    return

                if parsed.path == "/api/folders":
                    base = app_ref._get_primary_output_dir()
                    items = []
                    for bucket in ALL_BUCKETS:
                        bdir = base / bucket
                        if not bdir.exists():
                            continue
                        for sub in sorted(bdir.iterdir()):
                            if not sub.is_dir() or sub.name.startswith("."):
                                continue
                            if sub.name == "Projects":
                                for proj in sorted(sub.iterdir()):
                                    if proj.is_dir():
                                        cnt = sum(1 for x in proj.iterdir() if x.is_file())
                                        items.append({"bucket": bucket, "category": f"Projects/{proj.name}", "count": cnt})
                            else:
                                cnt = sum(1 for x in sub.iterdir() if x.is_file())
                                items.append({"bucket": bucket, "category": sub.name, "count": cnt})
                    self._send_json({"base": str(base), "items": items})
                    return

                if parsed.path == "/api/duplicates":
                    qs = urllib.parse.parse_qs(parsed.query)
                    custom_dir = qs.get("dir", [""])[0].strip()
                    if custom_dir:
                        dup_root = Path(custom_dir)
                    else:
                        dup_root = app_ref._get_primary_output_dir() / "Duplicates"
                    items = []
                    total_bytes = 0
                    if dup_root.exists() and dup_root.is_dir():
                        for f in dup_root.rglob("*"):
                            if f.is_file():
                                try:
                                    sz = f.stat().st_size
                                except OSError:
                                    sz = 0
                                total_bytes += sz
                                items.append(
                                    {
                                        "name": f.name,
                                        "path": str(f),
                                        "bucket": f.parent.name,
                                        "size_fmt": format_bytes(sz),
                                    }
                                )
                    self._send_json(
                        {
                            "dir": str(dup_root),
                            "items": items,
                            "count": len(items),
                            "total_fmt": format_bytes(total_bytes),
                        }
                    )
                    return

                self.send_error(404)

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                body = self._read_json()

                if parsed.path == "/api/reorganize-pick":
                    if not app_ref.controller.running:
                        self._send_json({"ok": False, "message": "Organizer is paused. Resume it first."})
                        return
                    chosen = pick_folder_dialog("Select Any Folder to Re-Organize with AI")
                    if not chosen:
                        self._send_json({"ok": False, "cancelled": True, "message": ""})
                        return
                    folder = Path(chosen)
                    cnt = 0
                    try:
                        for item in folder.rglob("*"):
                            if not item.is_file():
                                continue
                            mtype = get_media_type(item)
                            if not mtype:
                                continue
                            try:
                                rel = item.resolve().relative_to(folder.resolve())
                                top = rel.parts[0] if rel.parts else ""
                                if top in ("Private", "Duplicates", "Archive"):
                                    continue
                                if len(rel.parts) == 3 and top == mtype and rel.parts[1].lower() not in ("unsorted", "uncategorized"):
                                    continue
                            except (OSError, ValueError):
                                pass
                            cnt += 1
                    except OSError:
                        pass
                    self._send_json(
                        {
                            "ok": True,
                            "folder": str(folder),
                            "count": cnt,
                            "output": str(folder),
                        }
                    )
                    return

                if parsed.path == "/api/reorganize-confirm":
                    if not app_ref.controller.running:
                        self._send_json({"ok": False, "message": "Organizer is paused. Resume it first."})
                        return
                    folder_str = str(body.get("folder", "")).strip()
                    if not folder_str:
                        self._send_json({"ok": False, "message": "No folder provided."})
                        return
                    queued = app_ref.controller.trigger_reorganize_folder(Path(folder_str), app_ref.config)
                    self._send_json(
                        {
                            "ok": True,
                            "count": queued,
                            "message": f"🔄 Re-organizing {queued} file(s) strictly inside that Master Folder!",
                        }
                    )
                    return

                if parsed.path == "/api/scan-now":
                    if not app_ref.controller.running:
                        self._send_json({"ok": False, "message": "Organizer is paused. Resume it first."})
                        return
                    count = app_ref.controller.trigger_scan_now()
                    msg = f"⚡ Scanning {count} misplaced/unsorted file(s) now!" if count else "✔ All folders are already clean & organized!"
                    self._send_json({"ok": True, "count": count, "message": msg})
                    return

                if parsed.path == "/api/toggle":
                    if app_ref.controller.is_actively_running():
                        app_ref.controller.pause()
                    elif app_ref.controller.running and app_ref.controller.paused:
                        app_ref.controller.resume()
                    else:
                        app_ref.controller.start(
                            app_ref.config,
                            on_move_callback=app_ref._on_file_moved,
                            on_notify_callback=app_ref._on_task_notify,
                        )
                    self._send_json({"running": app_ref.controller.is_actively_running(), "paused": app_ref.controller.paused})
                    return

                if parsed.path == "/api/clear-history":
                    deleted = app_ref.db.clear_history()
                    app_ref.logger.info("[HISTORY] Cleared %d history record(s).", deleted)
                    self._send_json({"ok": True, "deleted": deleted, "message": f"Cleared {deleted} history record(s)."})
                    return

                if parsed.path == "/api/open-folder":
                    base = app_ref._get_primary_output_dir()
                    sub = str(body.get("subfolder", "")).strip()
                    p = base / sub if sub else base
                    if sub and not p.exists():
                        p.mkdir(parents=True, exist_ok=True)
                    if p.exists():
                        os.startfile(str(p))
                    self._send_json({"ok": True})
                    return

                if parsed.path == "/api/quick-setting":
                    key = str(body.get("key", "")).strip()
                    val = body.get("value")
                    allowed = {
                        "organize_mode",
                        "speed_mode",
                        "smart_rename",
                        "detect_duplicates",
                        "sensitive_vault",
                        "toast_notifications",
                        "offline_fallback",
                        "auto_start",
                        "ignore_patterns",
                    }
                    if key not in allowed:
                        self._send_json({"ok": False, "message": "Unknown setting."})
                        return
                    app_ref.config[key] = val
                    save_config(app_ref.config)
                    if key == "auto_start" and getattr(sys, "frozen", False):
                        exe_path = Path(sys.executable)
                        ico_path = exe_path.parent / "app_icon.ico"
                        set_auto_start(bool(val), exe_path, ico_path if ico_path.exists() else None)
                    if app_ref.controller.running and key != "toast_notifications":
                        app_ref.controller.start(app_ref.config, on_move_callback=app_ref._on_file_moved)
                    self._send_json({"ok": True, "key": key, "value": val})
                    return

                if parsed.path == "/api/toggle-bucket":
                    bucket = str(body.get("bucket", "")).strip()
                    enabled = bool(body.get("enabled", True))
                    if bucket not in ALL_BUCKETS:
                        self._send_json({"ok": False, "message": "Unknown bucket."})
                        return
                    eb = dict(app_ref.config.get("enabled_buckets") or {})
                    eb[bucket] = enabled
                    app_ref.config["enabled_buckets"] = eb
                    save_config(app_ref.config)
                    if app_ref.controller.running:
                        app_ref.controller.start(app_ref.config, on_move_callback=app_ref._on_file_moved)
                    self._send_json({"ok": True, "bucket": bucket, "enabled": enabled})
                    return

                if parsed.path == "/api/browse-folder":
                    title = str(body.get("title", "Select Folder"))
                    folder = pick_folder_dialog(title)
                    self._send_json({"folder": folder})
                    return

                if parsed.path == "/api/folder-rename":
                    bucket = str(body.get("bucket", "")).strip()
                    old_cat = str(body.get("old_category", "")).strip()
                    new_name = str(body.get("new_name", "")).strip()
                    if bucket not in ALL_BUCKETS or not old_cat or not new_name:
                        self._send_json({"ok": False, "message": "Invalid folder name."})
                        return
                    base = app_ref._get_primary_output_dir()
                    src = base / bucket / old_cat
                    dst = src.parent / new_name
                    if not src.exists():
                        self._send_json({"ok": False, "message": "Folder not found."})
                        return
                    if dst.exists():
                        self._send_json({"ok": False, "message": "Target folder already exists. Use Merge instead."})
                        return
                    src.rename(dst)
                    app_ref.logger.info("[FOLDER] Renamed '%s/%s' -> '%s'", bucket, old_cat, dst.relative_to(base))
                    self._send_json({"ok": True, "message": f"Renamed to {new_name}"})
                    return

                if parsed.path == "/api/folder-merge":
                    bucket = str(body.get("bucket", "")).strip()
                    src_cat = str(body.get("source_category", "")).strip()
                    dst_cat = str(body.get("target_category", "")).strip()
                    if bucket not in ALL_BUCKETS or not src_cat or not dst_cat or src_cat == dst_cat:
                        self._send_json({"ok": False, "message": "Select two different folders in the same bucket."})
                        return
                    base = app_ref._get_primary_output_dir()
                    src = base / bucket / src_cat
                    dst = base / bucket / dst_cat
                    if not src.exists():
                        self._send_json({"ok": False, "message": "Source folder not found."})
                        return
                    dst.mkdir(parents=True, exist_ok=True)
                    moved = 0
                    for f in list(src.iterdir()):
                        if f.is_file():
                            target = get_unique_destination(dst, f.name)
                            shutil.move(str(f), str(target))
                            moved += 1
                    try:
                        if not any(src.iterdir()):
                            src.rmdir()
                    except OSError:
                        pass
                    app_ref.logger.info("[FOLDER] Merged %d file(s) from '%s/%s' -> '%s/%s'", moved, bucket, src_cat, bucket, dst_cat)
                    self._send_json({"ok": True, "message": f"Combined {moved} file(s) into {bucket}/{dst_cat}"})
                    return

                if parsed.path == "/api/folder-delete-empty":
                    bucket = str(body.get("bucket", "")).strip()
                    cat = str(body.get("category", "")).strip()
                    if bucket not in ALL_BUCKETS or not cat:
                        self._send_json({"ok": False, "message": "Invalid folder."})
                        return
                    base = app_ref._get_primary_output_dir()
                    target = base / bucket / cat
                    if not target.exists() or not target.is_dir():
                        self._send_json({"ok": False, "message": "Folder not found."})
                        return
                    if any(target.iterdir()):
                        self._send_json({"ok": False, "message": "Only empty folders can be deleted here."})
                        return
                    target.rmdir()
                    app_ref.logger.info("[FOLDER] Deleted empty folder: %s/%s", bucket, cat)
                    self._send_json({"ok": True, "message": f"Deleted empty folder {bucket}/{cat}"})
                    return

                if parsed.path == "/api/duplicates-recycle":
                    custom_dir = str(body.get("dir", "")).strip()
                    dup_root = Path(custom_dir) if custom_dir else (app_ref._get_primary_output_dir() / "Duplicates")
                    single_path = str(body.get("path", "")).strip()
                    if single_path:
                        p = Path(single_path)
                        if p.exists() and send_to_recycle_bin(p):
                            app_ref.logger.info("[DUPLICATES] Sent '%s' to Recycle Bin.", p.name)
                            self._send_json({"ok": True, "message": f"Sent '{p.name}' to Recycle Bin."})
                        else:
                            self._send_json({"ok": False, "message": "File could not be recycled."})
                        return
                    recycled = 0
                    if dup_root.exists():
                        for f in list(dup_root.rglob("*")):
                            if f.is_file() and send_to_recycle_bin(f):
                                recycled += 1
                    app_ref.logger.info("[DUPLICATES] Sent %d duplicate file(s) from '%s' to Recycle Bin.", recycled, dup_root)
                    self._send_json({"ok": True, "message": f"Sent {recycled} duplicate(s) to Recycle Bin."})
                    return

                if parsed.path == "/api/empty-folders-scan":
                    chosen = pick_folder_dialog("Select Mother Folder to Scan Empty Child Folders")
                    if not chosen:
                        self._send_json({"ok": False, "cancelled": True})
                        return
                    mother = Path(chosen)
                    # Count all child directories that contain ZERO files anywhere inside them
                    empty_count = 0
                    try:
                        for d in mother.rglob("*"):
                            if d.is_dir():
                                has_file = any(x.is_file() for x in d.rglob("*"))
                                if not has_file:
                                    empty_count += 1
                    except OSError:
                        pass
                    self._send_json({"ok": True, "folder": str(mother), "count": empty_count})
                    return

                if parsed.path == "/api/empty-folders-remove":
                    folder_str = str(body.get("folder", "")).strip()
                    if not folder_str:
                        self._send_json({"ok": False, "message": "No mother folder provided."})
                        return
                    mother = Path(folder_str)
                    if not mother.exists() or not mother.is_dir():
                        self._send_json({"ok": False, "message": "Folder does not exist."})
                        return
                    mother_resolved = mother.resolve()
                    removed = 0
                    try:
                        all_dirs = [p for p in mother.rglob("*") if p.is_dir()]
                        all_dirs.sort(key=lambda p: len(p.parts), reverse=True)
                        for d in all_dirs:
                            if d.resolve() == mother_resolved:
                                continue
                            try:
                                if not any(d.iterdir()):
                                    d.rmdir()
                                    removed += 1
                            except OSError:
                                pass
                    except OSError:
                        pass
                    app_ref.logger.info("[EMPTY CLEANUP] Removed %d empty child folder(s) inside '%s'.", removed, mother)
                    self._send_json({"ok": True, "removed": removed, "message": f"🧹 Removed {removed} empty child folder(s)!"})
                    return

                if parsed.path == "/api/duplicate-action":
                    action = str(body.get("action", "")).strip()
                    p = Path(str(body.get("path", "")).strip())
                    if not p.exists():
                        self._send_json({"ok": False, "message": "File no longer exists."})
                        return
                    if action == "open":
                        os.startfile(str(p))
                        self._send_json({"ok": True, "message": f"Opened {p.name}"})
                        return
                    if action == "reveal":
                        subprocess.Popen(["explorer", "/select,", str(p)])
                        self._send_json({"ok": True, "message": ""})
                        return
                    self._send_json({"ok": False, "message": "Unknown action."})
                    return

                if parsed.path == "/api/replace-key":
                    key = str(body.get("api_key", "")).strip()
                    if not key:
                        self._send_json({"ok": False, "message": "Please enter a new Gemini API Key."})
                        return
                    try:
                        client = genai.Client(api_key=key)
                        client.models.generate_content(model=app_ref.config.get("model", DEFAULT_MODEL), contents="Say OK")
                    except Exception as exc:
                        msg = str(exc)
                        if "503" not in msg and "UNAVAILABLE" not in msg:
                            self._send_json({"ok": False, "message": f"Invalid API Key: {msg[:140]}"})
                            return
                    app_ref.config["api_key"] = key
                    save_config(app_ref.config)
                    app_ref.controller.start(app_ref.config, on_move_callback=app_ref._on_file_moved)
                    app_ref.logger.info("[API KEY] Replaced Gemini API Key and restarted organizer.")
                    self._send_json({"ok": True, "message": "✔ API Key verified & replaced!"})
                    return

                if parsed.path == "/api/remove-key":
                    app_ref.controller.stop()
                    app_ref.config["api_key"] = ""
                    save_config(app_ref.config)
                    app_ref.logger.info("[API KEY] Gemini API Key removed. Organizer paused.")
                    self._send_json({"ok": True, "message": "API Key removed. Organizer paused."})
                    return

                if parsed.path == "/api/vault-set-pin":
                    pin = str(body.get("pin", "")).strip()
                    if len(pin) < 4 or len(pin) > 8 or not pin.isdigit():
                        self._send_json({"ok": False, "message": "PIN must be 4 to 8 digits."})
                        return
                    app_ref.config["vault_pin_hash"] = hash_pin(pin)
                    save_config(app_ref.config)
                    self._send_json({"ok": True, "message": "✔ Private Vault PIN saved!"})
                    return

                if parsed.path == "/api/vault-lock":
                    if not app_ref.config.get("vault_pin_hash"):
                        self._send_json({"ok": False, "message": "Set a PIN first before locking."})
                        return
                    vault_dir = app_ref._get_primary_output_dir() / "Private" / "Sensitive"
                    vault_dir.mkdir(parents=True, exist_ok=True)
                    set_folder_hidden_windows(vault_dir, True)
                    app_ref.config["vault_locked"] = True
                    save_config(app_ref.config)
                    self._send_json({"ok": True, "message": "🔒 Private Vault locked & hidden!"})
                    return

                if parsed.path == "/api/vault-unlock":
                    pin = str(body.get("pin", "")).strip()
                    stored = str(app_ref.config.get("vault_pin_hash", ""))
                    if stored and hash_pin(pin) != stored:
                        self._send_json({"ok": False, "message": "✖ Incorrect PIN!"})
                        return
                    vault_dir = app_ref._get_primary_output_dir() / "Private" / "Sensitive"
                    vault_dir.mkdir(parents=True, exist_ok=True)
                    set_folder_hidden_windows(vault_dir, False)
                    app_ref.config["vault_locked"] = False
                    save_config(app_ref.config)
                    os.startfile(str(vault_dir))
                    self._send_json({"ok": True, "message": "🔓 Private Vault unlocked & opened!"})
                    return

                if parsed.path == "/api/export-settings":
                    dest = save_json_dialog()
                    if not dest:
                        self._send_json({"ok": False, "message": "Export cancelled."})
                        return
                    export_data = {k: v for k, v in app_ref.config.items() if k not in ("api_key", "vault_pin_hash")}
                    Path(dest).write_text(json.dumps(export_data, indent=2, ensure_ascii=False), encoding="utf-8")
                    self._send_json({"ok": True, "message": f"✔ Exported settings to {Path(dest).name}"})
                    return

                if parsed.path == "/api/import-settings":
                    src = open_json_dialog()
                    if not src:
                        self._send_json({"ok": False, "message": "Import cancelled."})
                        return
                    try:
                        loaded = json.loads(Path(src).read_text(encoding="utf-8"))
                        if not isinstance(loaded, dict):
                            raise ValueError("Invalid profile format.")
                        for k in (
                            "watch_folders", "watch_folder", "output_folder", "organize_mode", "speed_mode",
                            "enabled_buckets", "smart_rename", "detect_duplicates", "sensitive_vault",
                            "toast_notifications", "offline_fallback", "auto_start", "ignore_patterns", "custom_rules"
                        ):
                            if k in loaded:
                                app_ref.config[k] = loaded[k]
                        save_config(app_ref.config)
                        if app_ref.controller.running:
                            app_ref.controller.start(app_ref.config, on_move_callback=app_ref._on_file_moved)
                        self._send_json({"ok": True, "message": "✔ Settings profile imported & applied!"})
                    except Exception as exc:
                        self._send_json({"ok": False, "message": f"Import failed: {exc}"})
                    return

                if parsed.path == "/api/test-key":
                    key = str(body.get("api_key", "")).strip()
                    if not key:
                        self._send_json({"ok": False, "message": "API Key is empty."})
                        return
                    try:
                        client = genai.Client(api_key=key)
                        client.models.generate_content(model=app_ref.config.get("model", DEFAULT_MODEL), contents="Say OK")
                        self._send_json({"ok": True, "message": "Gemini API Key is valid!"})
                    except Exception as exc:
                        msg = str(exc)
                        if "503" in msg or "UNAVAILABLE" in msg:
                            self._send_json({"ok": True, "message": "API Key accepted (model temporarily busy)."})
                        else:
                            self._send_json({"ok": False, "message": f"Invalid key: {msg[:140]}"})
                    return

                if parsed.path == "/api/config":
                    api_key = str(body.get("api_key", "")).strip()
                    folders = [str(f).strip() for f in body.get("watch_folders", []) if str(f).strip()]
                    if not api_key:
                        self._send_json({"ok": False, "message": "API Key cannot be empty."})
                        return
                    if not folders:
                        self._send_json({"ok": False, "message": "At least one watched folder is required."})
                        return
                    app_ref.config.update(
                        {
                            "api_key": api_key,
                            "watch_folders": folders,
                            "watch_folder": folders[0],
                            "output_folder": str(body.get("output_folder", "")).strip(),
                            "organize_mode": body.get("organize_mode", "type"),
                            "speed_mode": body.get("speed_mode", "turbo"),
                            "smart_rename": bool(body.get("smart_rename", False)),
                            "detect_duplicates": bool(body.get("detect_duplicates", True)),
                            "sensitive_vault": bool(body.get("sensitive_vault", True)),
                            "toast_notifications": bool(body.get("toast_notifications", True)),
                            "offline_fallback": bool(body.get("offline_fallback", True)),
                            "auto_start": bool(body.get("auto_start", True)),
                            "ignore_patterns": str(body.get("ignore_patterns", "")).strip(),
                            "custom_rules": str(body.get("custom_rules", "")).strip(),
                        }
                    )
                    save_config(app_ref.config)
                    if getattr(sys, "frozen", False):
                        exe_path = Path(sys.executable)
                        ico_path = exe_path.parent / "app_icon.ico"
                        set_auto_start(app_ref.config["auto_start"], exe_path, ico_path if ico_path.exists() else None)
                    ok, msg = app_ref.controller.start(app_ref.config, on_move_callback=app_ref._on_file_moved)
                    self._send_json({"ok": ok, "message": msg})
                    return

                if parsed.path == "/api/undo-last":
                    rec = app_ref.db.get_last_undoable()
                    if not rec:
                        self._send_json({"ok": False, "message": "No recent moves to undo."})
                        return
                    ok, msg = app_ref._undo_record(rec)
                    self._send_json({"ok": ok, "message": msg})
                    return

                if parsed.path == "/api/undo-all":
                    recs = app_ref.db.get_all_undoable()
                    if not recs:
                        self._send_json({"ok": False, "count": 0, "message": "No moves available to undo."})
                        return
                    # Temporarily pause organizer while restoring all files so they aren't immediately re-moved
                    was_running = app_ref.controller.running
                    if was_running:
                        app_ref.controller.stop()
                    restored = 0
                    for rec in recs:
                        ok, _ = app_ref._undo_record(rec)
                        if ok:
                            restored += 1
                    app_ref.logger.info("[UNDO ALL] Restored %d of %d file(s). Organizer paused so files stay restored.", restored, len(recs))
                    self._send_json(
                        {
                            "ok": True,
                            "count": restored,
                            "message": f"⏪ Restored {restored} file(s) back to original locations! (Organizer paused)",
                        }
                    )
                    return

                if parsed.path == "/api/history-action":
                    rec_id = int(body.get("id", 0))
                    action = str(body.get("action", ""))
                    rec = app_ref.db.get_record(rec_id)
                    if not rec:
                        self._send_json({"ok": False, "message": "Record not found."})
                        return
                    p = Path(rec["dest_path"])
                    if action == "open":
                        if p.exists():
                            os.startfile(str(p))
                            self._send_json({"ok": True, "message": f"Opened {p.name}"})
                        else:
                            self._send_json({"ok": False, "message": "File no longer exists."})
                        return
                    if action == "reveal":
                        if p.exists():
                            subprocess.Popen(["explorer", "/select,", str(p)])
                            self._send_json({"ok": True, "message": ""})
                        else:
                            self._send_json({"ok": False, "message": "File no longer exists."})
                        return
                    if action == "undo":
                        ok, msg = app_ref._undo_record(rec)
                        self._send_json({"ok": ok, "message": msg})
                        return

                if parsed.path == "/api/cleanup-scan":
                    dirs = [Path(f) for f in app_ref.config.get("watch_folders", [])]
                    app_ref.cleanup_candidates = scan_old_cleanup_candidates(dirs, older_than_days=30)
                    total = sum(i["size"] for i in app_ref.cleanup_candidates)
                    items = [
                        {"name": i["path"].name, "size_fmt": format_bytes(i["size"]), "parent": str(i["path"].parent)}
                        for i in app_ref.cleanup_candidates
                    ]
                    self._send_json(
                        {
                            "items": items,
                            "summary": f"Found {len(items)} old file(s) ({format_bytes(total)})",
                        }
                    )
                    return

                if parsed.path == "/api/cleanup-recycle":
                    if not app_ref.cleanup_candidates:
                        self._send_json({"ok": False, "message": "No scanned files to clean."})
                        return
                    recycled = 0
                    for item in app_ref.cleanup_candidates:
                        if send_to_recycle_bin(item["path"]):
                            recycled += 1
                    app_ref.logger.info("[CLEANUP] Sent %d old file(s) to Windows Recycle Bin.", recycled)
                    app_ref.cleanup_candidates = []
                    self._send_json({"ok": True, "message": f"Sent {recycled} file(s) to Recycle Bin."})
                    return

                if parsed.path == "/api/cold-archive":
                    dirs = [Path(f) for f in app_ref.config.get("watch_folders", [])]
                    moved = archive_cold_files(dirs, older_than_days=60, logger=app_ref.logger)
                    self._send_json({"ok": True, "message": f"Archived {moved} cold file(s) into Archive/<Year>/."})
                    return

                self.send_error(404)

        # Bind to localhost on an available ephemeral port
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), APIHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _compute_state_etag(self) -> str:
        """Compute a fast ETag for the current state to enable conditional GET (304)."""
        parts = [
            str(self.controller.is_actively_running()),
            str(self.controller.paused),
            str(self.controller.get_busy_state()),
            str(self.controller.get_master_progress()),
            str(self.last_notification.get("id") if self.last_notification else 0),
            str(self.db.get_stats()["total_files"]),
            str(self._last_log_mtime),
        ]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]

    def _get_primary_output_dir(self) -> Path:
        out = str(self.config.get("output_folder", "")).strip()
        if out:
            return Path(out).expanduser()
        folders = self.config.get("watch_folders") or [str(get_default_downloads_dir())]
        return Path(folders[0]).expanduser()

    def _undo_record(self, rec: dict) -> tuple[bool, str]:
        src = Path(rec["dest_path"])
        orig = Path(rec["original_path"])
        if not src.exists():
            return False, "File no longer exists at destination."
        orig.parent.mkdir(parents=True, exist_ok=True)
        restore_path = get_unique_destination(orig.parent, orig.name)
        try:
            shutil.move(str(src), str(restore_path))
            self.db.mark_undone(int(rec["id"]))
            self.logger.info("[UNDO] Restored '%s' -> '%s'", src.name, restore_path)
            return True, f"↩ Restored {restore_path.name}"
        except Exception as exc:
            return False, f"Undo failed: {exc}"

    def open_dashboard_window(self) -> None:
        with self._window_lock:
            # If a Dashboard window is already open, bring it to front instead of spawning a second one
            if focus_existing_dashboard_window():
                return
            # Guard against rapid double-click spawning two windows before the first finishes appearing
            now = time.time()
            if now - self._last_window_launch < 2.5:
                return
            self._last_window_launch = now

        url = f"http://127.0.0.1:{self.port}/"
        browser = find_app_browser()
        if browser is not None:
            profile_dir = get_appdata_dir() / "ui_profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            try:
                subprocess.Popen(
                    [
                        str(browser),
                        f"--app={url}",
                        "--window-size=1180,760",
                        f"--user-data-dir={profile_dir}",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except Exception:
                pass
        webbrowser.open(url)

    def _signal_watcher_loop(self) -> None:
        while not self.stop_app_event.is_set():
            if self.show_signal_file.exists():
                try:
                    self.show_signal_file.unlink()
                except OSError:
                    pass
                self.open_dashboard_window()
            self.stop_app_event.wait(0.8)

    def quit_app(self, icon=None, item=None) -> None:
        self.stop_app_event.set()
        close_existing_dashboard_windows()
        self.controller.stop()
        if self.server is not None:
            try:
                self.server.shutdown()
            except Exception:
                pass
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass

    def run(self) -> None:
        threading.Thread(target=self._signal_watcher_loop, daemon=True).start()

        if not self.start_minimized:
            self.open_dashboard_window()

        icon_img = create_app_icon_image(64)
        menu = pystray.Menu(
            pystray.MenuItem("Open Dashboard", lambda _i, _it: self.open_dashboard_window(), default=True),
            pystray.MenuItem(
                lambda _it: "Pause Organizer" if self.controller.is_actively_running() else "Resume Organizer",
                lambda _i, _it: (
                    self.controller.pause()
                    if self.controller.is_actively_running()
                    else (
                        self.controller.resume()
                        if self.controller.running and self.controller.paused
                        else self.controller.start(
                            self.config,
                            on_move_callback=self._on_file_moved,
                            on_notify_callback=self._on_task_notify,
                        )
                    )
                ),
            ),
            pystray.MenuItem(
                "Open Primary Folder",
                lambda _i, _it: os.startfile(str(Path((self.config.get("watch_folders") or [str(get_default_downloads_dir())])[0]))),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self.quit_app),
        )
        self.tray_icon = pystray.Icon(APP_NAME, icon_img, APP_NAME, menu)
        self.tray_icon.run()


def main() -> int:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--minimized", action="store_true", help="Start minimized in the System Tray.")
    args = parser.parse_args()

    mutex = acquire_single_instance_mutex("Global\\AIDownloadOrganizerAppMutex")
    if mutex is None:
        try:
            (get_appdata_dir() / ".show_window").write_text("show", encoding="utf-8")
        except OSError:
            pass
        return 0

    app = ModernOrganizerApp(start_minimized=args.minimized)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
