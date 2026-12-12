"""Shared configuration, paths, icon generation, and Windows shortcut helpers."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

APP_NAME = "AI Download Organizer"
APP_VERSION = "3.0.0"
APP_EXE_NAME = "AIDownloadOrganizer.exe"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_BUCKETS = ("Images", "Videos", "Audio", "Documents", "Archives", "Software", "Design", "Code")


def get_appdata_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    path = Path(base) / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_install_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Programs" / APP_NAME


def get_config_path() -> Path:
    return get_appdata_dir() / "config.json"


def get_log_path() -> Path:
    return get_appdata_dir() / "organizer.log"


def get_db_path() -> Path:
    return get_appdata_dir() / "organizer.db"


def get_default_downloads_dir() -> Path:
    return Path.home() / "Downloads"


def load_config() -> dict[str, Any]:
    default_dl = str(get_default_downloads_dir())
    defaults: dict[str, Any] = {
        "api_key": "",
        "model": DEFAULT_MODEL,
        "watch_folder": default_dl,
        "watch_folders": [default_dl],
        "output_folder": "",              # Empty = organize inside each watched folder
        "max_video_upload_mb": 100,
        "auto_start": True,
        "organize_mode": "type",          # "type" or "project"
        "speed_mode": "turbo",            # "eco" (2), "balanced" (4), "turbo" (6)
        "enabled_buckets": {b: True for b in DEFAULT_BUCKETS},
        "smart_rename": False,
        "detect_duplicates": True,
        "sensitive_vault": True,
        "vault_pin_hash": "",
        "vault_locked": False,
        "toast_notifications": True,
        "offline_fallback": True,
        "ignore_patterns": ".iso, .torrent",
        "custom_rules": "",
    }
    cfg_path = get_config_path()
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                defaults.update(loaded)
        except Exception:
            pass
    # Ensure all buckets exist in enabled_buckets
    eb = defaults.get("enabled_buckets")
    if not isinstance(eb, dict):
        eb = {}
    defaults["enabled_buckets"] = {b: bool(eb.get(b, True)) for b in DEFAULT_BUCKETS}
    # Keep watch_folders in sync with legacy watch_folder
    folders = defaults.get("watch_folders")
    if not isinstance(folders, list) or not folders:
        wf = str(defaults.get("watch_folder", "")).strip() or default_dl
        defaults["watch_folders"] = [wf]
    else:
        defaults["watch_folder"] = str(folders[0])
    return defaults


def save_config(config: dict[str, Any]) -> Path:
    cfg_path = get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    return cfg_path


def create_app_icon_image(size: int = 256) -> Image.Image:
    """Draw a clean modern folder + AI sparkle icon."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded indigo background
    pad = int(size * 0.06)
    radius = int(size * 0.22)
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        fill=(37, 99, 235, 255),
    )

    # Folder tab
    draw.rounded_rectangle(
        [int(size * 0.18), int(size * 0.24), int(size * 0.48), int(size * 0.40)],
        radius=int(size * 0.05),
        fill=(147, 197, 253, 255),
    )

    # Folder body
    draw.rounded_rectangle(
        [int(size * 0.18), int(size * 0.32), int(size * 0.82), int(size * 0.76)],
        radius=int(size * 0.07),
        fill=(255, 255, 255, 245),
    )

    # Cyan/Indigo AI 4-point sparkle in center of folder
    cx, cy = int(size * 0.50), int(size * 0.54)
    r_outer = int(size * 0.14)
    r_inner = int(size * 0.045)
    sparkle = [
        (cx, cy - r_outer),
        (cx + r_inner, cy - r_inner),
        (cx + r_outer, cy),
        (cx + r_inner, cy + r_inner),
        (cx, cy + r_outer),
        (cx - r_inner, cy + r_inner),
        (cx - r_outer, cy),
        (cx - r_inner, cy - r_inner),
    ]
    draw.polygon(sparkle, fill=(37, 99, 235, 255))

    return img


def ensure_ico_file(dest_path: Path) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    img = create_app_icon_image(256)
    img.save(dest_path, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (32, 32), (16, 16)])
    return dest_path


def create_windows_shortcut(
    shortcut_path: Path,
    target_path: Path,
    arguments: str = "",
    working_dir: Path | None = None,
    icon_path: Path | None = None,
    description: str = APP_NAME,
) -> bool:
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    wd = str(working_dir or target_path.parent)
    ico = str(icon_path) if icon_path and icon_path.exists() else str(target_path)

    def esc(val: str) -> str:
        return val.replace("'", "''")

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{esc(str(shortcut_path))}'); "
        f"$s.TargetPath = '{esc(str(target_path))}'; "
        f"$s.Arguments = '{esc(arguments)}'; "
        f"$s.WorkingDirectory = '{esc(wd)}'; "
        f"$s.IconLocation = '{esc(ico)}'; "
        f"$s.Description = '{esc(description)}'; "
        "$s.Save()"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
        capture_output=True,
        text=True,
        creationflags=creationflags,
    )
    return res.returncode == 0 and shortcut_path.exists()


def get_startup_shortcut_path() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / f"{APP_NAME}.lnk"


def set_auto_start(enabled: bool, exe_path: Path, icon_path: Path | None = None) -> bool:
    lnk = get_startup_shortcut_path()
    if enabled:
        return create_windows_shortcut(
            shortcut_path=lnk,
            target_path=exe_path,
            arguments="--minimized",
            working_dir=exe_path.parent,
            icon_path=icon_path,
            description=f"{APP_NAME} (Auto-Start)",
        )
    else:
        if lnk.exists():
            try:
                lnk.unlink()
            except OSError:
                return False
        return True
