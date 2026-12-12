"""
AI Download Organizer — Standalone Windows Setup Wizard
Requires a valid Gemini API Key before installation can proceed,
allows choosing any custom folder to organize, and installs the standalone app.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
import winreg
from pathlib import Path
from tkinter import filedialog, messagebox

from google import genai

from app_config import (
    APP_EXE_NAME,
    APP_NAME,
    APP_VERSION,
    DEFAULT_MODEL,
    create_windows_shortcut,
    ensure_ico_file,
    get_appdata_dir,
    get_default_downloads_dir,
    get_install_dir,
    save_config,
    set_auto_start,
)

BG_DARK = "#0F172A"
BG_CARD = "#1E293B"
BG_INPUT = "#0B1120"
FG_PRIMARY = "#F8FAFC"
FG_MUTED = "#94A3B8"
ACCENT = "#3B82F6"
ACCENT_HOVER = "#2563EB"
SUCCESS = "#22C55E"
DANGER = "#EF4444"
BORDER = "#334155"


def get_payload_exe_path() -> Path:
    """Locate the embedded AIDownloadOrganizer.exe inside PyInstaller bundle or dist/."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidate = Path(sys._MEIPASS) / "payload" / APP_EXE_NAME
        if candidate.exists():
            return candidate
    local = Path(__file__).resolve().parent / "dist" / APP_EXE_NAME
    return local


def stop_running_instances() -> None:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(
        ["taskkill", "/F", "/T", "/IM", APP_EXE_NAME],
        capture_output=True,
        creationflags=creationflags,
    )
    time.sleep(1.5)


def register_uninstaller(install_dir: Path, exe_path: Path, ico_path: Path, uninstall_bat: Path) -> None:
    reg_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\AIDownloadOrganizer"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
        winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
        winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "AI Download Organizer")
        winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(install_dir))
        winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(ico_path if ico_path.exists() else exe_path))
        winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'cmd.exe /c "{uninstall_bat}"')
        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)


def write_uninstall_script(install_dir: Path) -> Path:
    uninstall_bat = install_dir / "uninstall.bat"
    appdata_dir = get_appdata_dir()
    startup_lnk = (
        Path(os.environ.get("APPDATA", ""))
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
        / f"{APP_NAME}.lnk"
    )
    start_menu_lnk = (
        Path(os.environ.get("APPDATA", ""))
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / f"{APP_NAME}.lnk"
    )
    desktop_lnk = Path.home() / "Desktop" / f"{APP_NAME}.lnk"

    content = f"""@echo off
title Uninstall {APP_NAME}
echo Stopping {APP_NAME}...
taskkill /F /IM {APP_EXE_NAME} >nul 2>&1
timeout /t 2 /nobreak >nul
echo Removing shortcuts and registry entry...
if exist "{startup_lnk}" del /f /q "{startup_lnk}"
if exist "{start_menu_lnk}" del /f /q "{start_menu_lnk}"
if exist "{desktop_lnk}" del /f /q "{desktop_lnk}"
reg delete "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\AIDownloadOrganizer" /f >nul 2>&1
echo Removing configuration...
if exist "{appdata_dir}" rmdir /s /q "{appdata_dir}"
echo {APP_NAME} has been uninstalled.
start "" /b cmd /c "timeout /t 2 /nobreak >nul & rmdir /s /q \\"{install_dir}\\""
exit /b 0
"""
    uninstall_bat.write_text(content, encoding="utf-8")
    return uninstall_bat


class SetupWizard:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} Setup v{APP_VERSION}")
        self.root.geometry("620x470")
        self.root.resizable(False, False)
        self.root.configure(bg=BG_DARK)

        # Center on screen
        self.root.update_idletasks()
        x = (self.root.winfo_screenwidth() - 620) // 2
        y = (self.root.winfo_screenheight() - 470) // 2
        self.root.geometry(f"620x470+{x}+{y}")

        self.api_key = ""
        self.watch_folder = str(get_default_downloads_dir())
        self.auto_start = True
        self.desktop_shortcut = True
        self.launch_after = True
        self.installed_exe: Path | None = None

        self.container = tk.Frame(self.root, bg=BG_DARK)
        self.container.pack(fill=tk.BOTH, expand=True)

        self._show_step_api_key()

    def _clear(self) -> None:
        for widget in self.container.winfo_children():
            widget.destroy()

    def _header(self, step_text: str, title: str, subtitle: str) -> None:
        hdr = tk.Frame(self.container, bg=BG_CARD, padx=26, pady=18)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text=step_text, font=("Segoe UI", 8, "bold"), bg=BG_CARD, fg=ACCENT).pack(anchor="w")
        tk.Label(hdr, text=title, font=("Segoe UI", 15, "bold"), bg=BG_CARD, fg=FG_PRIMARY).pack(anchor="w", pady=(2, 2))
        tk.Label(hdr, text=subtitle, font=("Segoe UI", 9), bg=BG_CARD, fg=FG_MUTED).pack(anchor="w")

    # ------------------------------------------------------------------
    # STEP 1: MANDATORY API KEY
    # ------------------------------------------------------------------
    def _show_step_api_key(self) -> None:
        self._clear()
        self._header(
            "STEP 1 OF 3  •  REQUIRED",
            f"Welcome to {APP_NAME}",
            "A valid Gemini API Key is required to install and run this software.",
        )

        body = tk.Frame(self.container, bg=BG_DARK, padx=26, pady=22)
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            body,
            text="Enter your Gemini API Key (Required):",
            font=("Segoe UI", 10, "bold"),
            bg=BG_DARK,
            fg=FG_PRIMARY,
        ).pack(anchor="w", pady=(0, 6))

        key_row = tk.Frame(body, bg=BG_DARK)
        key_row.pack(fill=tk.X, pady=(0, 8))

        self.key_var = tk.StringVar(value=self.api_key)
        self.show_key = False
        self.key_entry = tk.Entry(
            key_row,
            textvariable=self.key_var,
            show="•",
            font=("Segoe UI", 11),
            bg=BG_INPUT,
            fg=FG_PRIMARY,
            insertbackground=FG_PRIMARY,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        self.key_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=8, padx=(0, 8))
        self.key_entry.focus_set()

        self.show_btn = tk.Button(
            key_row,
            text="Show",
            command=self._toggle_show_key,
            font=("Segoe UI", 9),
            bg="#334155",
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=12,
            pady=7,
            cursor="hand2",
        )
        self.show_btn.pack(side=tk.LEFT)

        link = tk.Label(
            body,
            text="Need a free Gemini API Key? Click here to get one from Google AI Studio ↗",
            font=("Segoe UI", 9, "underline"),
            bg=BG_DARK,
            fg="#60A5FA",
            cursor="hand2",
        )
        link.pack(anchor="w", pady=(2, 14))
        link.bind("<Button-1>", lambda _e: webbrowser.open("https://aistudio.google.com/apikey"))

        self.key_status = tk.Label(
            body,
            text="Note: Installation will not proceed unless a valid Gemini API Key is provided.",
            font=("Segoe UI", 9),
            bg=BG_DARK,
            fg=FG_MUTED,
            wraplength=550,
            justify=tk.LEFT,
        )
        self.key_status.pack(anchor="w", pady=(4, 0))

        # Footer buttons
        footer = tk.Frame(self.container, bg=BG_CARD, padx=26, pady=14)
        footer.pack(fill=tk.X, side=tk.BOTTOM)

        tk.Button(
            footer,
            text="Cancel",
            command=self.root.destroy,
            font=("Segoe UI", 9),
            bg="#334155",
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=16,
            pady=7,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        self.next_btn = tk.Button(
            footer,
            text="Verify API Key & Continue →",
            command=self._verify_and_continue,
            font=("Segoe UI", 9, "bold"),
            bg=ACCENT,
            fg=FG_PRIMARY,
            activebackground=ACCENT_HOVER,
            activeforeground=FG_PRIMARY,
            relief=tk.FLAT,
            padx=18,
            pady=7,
            cursor="hand2",
        )
        self.next_btn.pack(side=tk.RIGHT)

    def _toggle_show_key(self) -> None:
        self.show_key = not self.show_key
        self.key_entry.configure(show="" if self.show_key else "•")
        self.show_btn.configure(text="Hide" if self.show_key else "Show")

    def _verify_and_continue(self) -> None:
        key = self.key_var.get().strip()
        if not key:
            self.key_status.configure(
                text="✖ API Key is required! Installation cannot continue without an API Key.",
                fg=DANGER,
            )
            return

        self.next_btn.configure(state=tk.DISABLED, text="Verifying API Key...")
        self.key_status.configure(text="Checking your Gemini API Key with Google...", fg="#60A5FA")

        def worker() -> None:
            try:
                client = genai.Client(api_key=key)
                client.models.generate_content(model=DEFAULT_MODEL, contents="Say OK")
                self.api_key = key
                self.root.after(0, self._show_step_folder)
            except Exception as exc:
                msg = str(exc)
                # 503 UNAVAILABLE means the key was authenticated, model is just temporarily busy
                if "503" in msg or "UNAVAILABLE" in msg:
                    self.api_key = key
                    self.root.after(0, self._show_step_folder)
                else:
                    err_text = (
                        "✖ Invalid API Key or connection error! Please check your Gemini API Key and internet connection.\n"
                        f"Details: {msg[:180]}"
                    )
                    self.root.after(0, lambda: self._on_key_failed(err_text))

        threading.Thread(target=worker, daemon=True).start()

    def _on_key_failed(self, err_text: str) -> None:
        self.key_status.configure(text=err_text, fg=DANGER)
        self.next_btn.configure(state=tk.NORMAL, text="Verify API Key & Continue →")

    # ------------------------------------------------------------------
    # STEP 2: CUSTOMIZE FOLDER & OPTIONS
    # ------------------------------------------------------------------
    def _show_step_folder(self) -> None:
        self._clear()
        self._header(
            "STEP 2 OF 3  •  CUSTOMIZE",
            "Choose Folder to Organize",
            "Select any folder on this PC. All files inside will be automatically sorted by AI.",
        )

        body = tk.Frame(self.container, bg=BG_DARK, padx=26, pady=20)
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            body,
            text="Target Folder to Watch & Organize:",
            font=("Segoe UI", 10, "bold"),
            bg=BG_DARK,
            fg=FG_PRIMARY,
        ).pack(anchor="w", pady=(0, 6))

        row = tk.Frame(body, bg=BG_DARK)
        row.pack(fill=tk.X, pady=(0, 14))

        self.folder_var = tk.StringVar(value=self.watch_folder)
        tk.Entry(
            row,
            textvariable=self.folder_var,
            font=("Segoe UI", 10),
            bg=BG_INPUT,
            fg=FG_PRIMARY,
            insertbackground=FG_PRIMARY,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=BORDER,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=7, padx=(0, 8))

        tk.Button(
            row,
            text="Browse...",
            command=self._browse_folder,
            font=("Segoe UI", 9, "bold"),
            bg=ACCENT,
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=14,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        tk.Label(
            body,
            text=f"Install Location: {get_install_dir()}",
            font=("Segoe UI", 8),
            bg=BG_DARK,
            fg=FG_MUTED,
        ).pack(anchor="w", pady=(0, 14))

        self.autostart_var = tk.BooleanVar(value=self.auto_start)
        self.desktop_var = tk.BooleanVar(value=self.desktop_shortcut)
        self.launch_var = tk.BooleanVar(value=self.launch_after)

        for text, var in [
            ("Start automatically when Windows starts (Recommended)", self.autostart_var),
            ("Create a Desktop shortcut", self.desktop_var),
            ("Launch AI Download Organizer right after installation", self.launch_var),
        ]:
            tk.Checkbutton(
                body,
                text=text,
                variable=var,
                font=("Segoe UI", 9),
                bg=BG_DARK,
                fg=FG_PRIMARY,
                selectcolor=BG_INPUT,
                activebackground=BG_DARK,
                activeforeground=FG_PRIMARY,
            ).pack(anchor="w", pady=3)

        footer = tk.Frame(self.container, bg=BG_CARD, padx=26, pady=14)
        footer.pack(fill=tk.X, side=tk.BOTTOM)

        tk.Button(
            footer,
            text="← Back",
            command=self._show_step_api_key,
            font=("Segoe UI", 9),
            bg="#334155",
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=16,
            pady=7,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        tk.Button(
            footer,
            text="Install Now →",
            command=self._start_install,
            font=("Segoe UI", 9, "bold"),
            bg=SUCCESS,
            fg="#052E16",
            activebackground="#16A34A",
            activeforeground="#052E16",
            relief=tk.FLAT,
            padx=20,
            pady=7,
            cursor="hand2",
        ).pack(side=tk.RIGHT)

    def _browse_folder(self) -> None:
        chosen = filedialog.askdirectory(
            title="Select Folder to Organize",
            initialdir=self.folder_var.get() or str(get_default_downloads_dir()),
        )
        if chosen:
            self.folder_var.set(str(Path(chosen)))

    # ------------------------------------------------------------------
    # STEP 3: INSTALLING
    # ------------------------------------------------------------------
    def _start_install(self) -> None:
        folder = Path(self.folder_var.get().strip())
        if not folder.exists() or not folder.is_dir():
            messagebox.showerror(APP_NAME, "Please select a valid folder that exists.")
            return

        self.watch_folder = str(folder)
        self.auto_start = bool(self.autostart_var.get())
        self.desktop_shortcut = bool(self.desktop_var.get())
        self.launch_after = bool(self.launch_var.get())

        self._clear()
        self._header("STEP 3 OF 3  •  INSTALLING", f"Installing {APP_NAME}...", "Please wait a few seconds.")

        body = tk.Frame(self.container, bg=BG_DARK, padx=26, pady=30)
        body.pack(fill=tk.BOTH, expand=True)

        self.install_status = tk.Label(
            body,
            text="Preparing installation...",
            font=("Segoe UI", 10),
            bg=BG_DARK,
            fg=FG_PRIMARY,
        )
        self.install_status.pack(anchor="w", pady=(10, 8))

        threading.Thread(target=self._run_install_worker, daemon=True).start()

    def _set_install_status(self, text: str) -> None:
        self.root.after(0, lambda: self.install_status.configure(text=text))

    def _run_install_worker(self) -> None:
        try:
            payload = get_payload_exe_path()
            if not payload.exists():
                raise FileNotFoundError(f"Application payload not found: {payload}")

            self._set_install_status("Stopping any previous instance...")
            stop_running_instances()

            install_dir = get_install_dir()
            install_dir.mkdir(parents=True, exist_ok=True)
            dest_exe = install_dir / APP_EXE_NAME

            self._set_install_status("Copying application files...")
            last_copy_err: Exception | None = None
            for attempt in range(5):
                try:
                    shutil.copy2(payload, dest_exe)
                    last_copy_err = None
                    break
                except PermissionError as exc:
                    last_copy_err = exc
                    stop_running_instances()
                    time.sleep(1.0)
            if last_copy_err is not None:
                raise last_copy_err

            self._set_install_status("Creating icon and uninstaller...")
            ico_path = ensure_ico_file(install_dir / "app_icon.ico")
            uninstall_bat = write_uninstall_script(install_dir)

            self._set_install_status("Saving your API key and folder configuration...")
            save_config(
                {
                    "api_key": self.api_key,
                    "model": DEFAULT_MODEL,
                    "watch_folder": self.watch_folder,
                    "watch_folders": [self.watch_folder],
                    "max_video_upload_mb": 100,
                    "auto_start": self.auto_start,
                    "organize_mode": "type",
                    "smart_rename": False,
                    "detect_duplicates": True,
                    "sensitive_vault": True,
                    "toast_notifications": True,
                    "offline_fallback": True,
                    "ignore_patterns": ".iso, .torrent",
                    "custom_rules": "",
                }
            )

            self._set_install_status("Creating shortcuts & registering Windows app...")
            start_menu_lnk = (
                Path(os.environ.get("APPDATA", ""))
                / "Microsoft"
                / "Windows"
                / "Start Menu"
                / "Programs"
                / f"{APP_NAME}.lnk"
            )
            create_windows_shortcut(start_menu_lnk, dest_exe, icon_path=ico_path)

            if self.desktop_shortcut:
                desktop_lnk = Path.home() / "Desktop" / f"{APP_NAME}.lnk"
                create_windows_shortcut(desktop_lnk, dest_exe, icon_path=ico_path)

            set_auto_start(self.auto_start, dest_exe, icon_path=ico_path)
            register_uninstaller(install_dir, dest_exe, ico_path, uninstall_bat)

            self.installed_exe = dest_exe
            self.root.after(0, self._show_step_done)
        except Exception as exc:
            self.root.after(0, lambda: self._on_install_error(str(exc)))

    def _on_install_error(self, err: str) -> None:
        messagebox.showerror(f"{APP_NAME} Setup", f"Installation failed:\n{err}")
        self._show_step_folder()

    # ------------------------------------------------------------------
    # STEP 4: COMPLETE
    # ------------------------------------------------------------------
    def _show_step_done(self) -> None:
        self._clear()
        self._header(
            "INSTALLATION COMPLETE",
            f"{APP_NAME} is ready!",
            "Your files will now be automatically organized by Gemini AI.",
        )

        body = tk.Frame(self.container, bg=BG_DARK, padx=26, pady=24)
        body.pack(fill=tk.BOTH, expand=True)

        summary = (
            f"✔ Installed to:\n   {get_install_dir()}\n\n"
            f"✔ Watching & Organizing:\n   {self.watch_folder}\n\n"
            "✔ Tip: You can change the folder, pause/resume, or view live logs anytime "
            "from the System Tray icon or the Start Menu shortcut."
        )
        tk.Label(
            body,
            text=summary,
            font=("Segoe UI", 10),
            bg=BG_DARK,
            fg=FG_PRIMARY,
            justify=tk.LEFT,
            wraplength=560,
        ).pack(anchor="w")

        footer = tk.Frame(self.container, bg=BG_CARD, padx=26, pady=14)
        footer.pack(fill=tk.X, side=tk.BOTTOM)

        tk.Button(
            footer,
            text="Finish",
            command=self._finish,
            font=("Segoe UI", 10, "bold"),
            bg=SUCCESS,
            fg="#052E16",
            activebackground="#16A34A",
            activeforeground="#052E16",
            relief=tk.FLAT,
            padx=26,
            pady=8,
            cursor="hand2",
        ).pack(side=tk.RIGHT)

    def _finish(self) -> None:
        if self.launch_after and self.installed_exe and self.installed_exe.exists():
            try:
                subprocess.Popen([str(self.installed_exe)], cwd=str(self.installed_exe.parent))
            except Exception:
                pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> int:
    wizard = SetupWizard()
    wizard.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
