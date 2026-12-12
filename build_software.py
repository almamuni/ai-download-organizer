"""Versioned build script: outputs dist/AI-Download-Organizer-Setup-v<APP_VERSION>.exe without overwriting older versions.
Optimized for minimal binary size and fastest startup.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from app_config import APP_EXE_NAME, APP_VERSION, ensure_ico_file

ROOT = Path(__file__).resolve().parent
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
ASSETS = ROOT / "assets"
DIST = ROOT / "dist"
PAYLOAD_DIR = ROOT / "build" / f"payload-v{APP_VERSION}"

# Modules to exclude from PyInstaller bundle (unused stdlib, tests, etc.)
EXCLUDES = [
    # Standard library test modules
    "test", "tests", "unittest", "doctest", "pytest",
    # Unused stdlib modules
    "pdb", "profile", "pstats", "cProfile",
    "sqlite3",  # We only use it but PyInstaller includes it automatically - keep
    "tkinter", "turtle", "idlelib", "turtledemo",
    "lib2to3", "distutils", "ensurepip", "venv", "pydoc", "pydoc_data",
    "html", "xmlrpc", "cgi", "cgitb", "webbrowser", "antigravity", "this", "stringprep",
    "nntplib", "poplib", "imaplib", "smtplib", "ftplib", "telnetlib", "uu", "quopri", "base64",
    "binascii", "binhex", "mailbox", "mailcap", "mimetools", "mimetypes",  # mimetypes used but let it be included
    "rfc822", "multifile", "netrc", "robotparser",
    "msilib", "msvcrt", "winreg", "winsound", "ossaudiodev", "spwd", "grp", "crypt", "nis",
    "readline", "rlcompleter", "pty", "tty", "termios",
    "audioop", "aifc", "sunau", "wave", "chunk", "colorsys", "imghdr", "sndhdr", "ossaudiodev",
    "pipes", "popen2", "commands", "dircache", "statvfs", "fpformat",
    "formatter", "curses", "curses.ascii", "curses.panel", "curses.textpad", "curses.util",
    "ptyprocess", "asyncio.subprocess", "asyncio.windows_events", "asyncio.windows_utils",
    "concurrent.futures.process",
    # Unused 3rd party
    "certifi", "charset_normalizer", "idna", "urllib3", "requests",  # Not used (google-genai has its own HTTP)
    "packaging", "pyparsing", "typing_extensions",  # transitive deps
    "pip", "setuptools", "wheel", "pkg_resources",  # Build tools
    "IPython", "ipykernel", "jupyter", "notebook", "jupyter_client", "jupyter_core",
    "matplotlib", "numpy", "scipy", "pandas", "PIL.ImageShow", "PIL.ImageFont", "PIL.ImageDraw2",
    "pydantic.v1", "pydantic_core", "typing_extensions", "annotated_types",
    # Google genai internals we don't use
    "google.ai.generativelanguage_v1beta", "google.api_core", "google.auth", "google.oauth2",
    "google.cloud", "google.rpc", "google.type", "google.longrunning",
]

HIDDEN_IMPORTS = [
    "pystray._win32",
    "PIL._tkinter_finder",
    "google.genai",
    "google.genai.types",
    "google.genai.client",
    "watchdog.observers",
    "watchdog.events",
    "watchdog.observers.api",
    "watchdog.observers.winapi",
    "watchdog.utils",
    "watchdog.utils.win32",
    "watchdog.utils.dirsnapshot",
    "ctypes.wintypes",
]

def run_step(cmd: list[str], title: str) -> None:
    print(f"\n=== {title} ===")
    print(" ".join(cmd))
    res = subprocess.run(cmd, cwd=str(ROOT))
    if res.returncode != 0:
        raise RuntimeError(f"Step failed ({res.returncode}): {title}")


def build_pyinstaller_cmd(*, distpath: str, name: str, icon: str, add_data: list[str], entry: str, extra_args: list[str] | None = None) -> list[str]:
    """Build optimized PyInstaller command with exclusions."""
    cmd = [
        str(VENV_PY), "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onefile", "--windowed",
        "--distpath", distpath,
        "--name", name,
        "--icon", icon,
        "--strip",  # Strip debug symbols
        "--noupx",  # No UPX (faster startup, slightly larger but avoids AV false positives)
    ]
    for excl in EXCLUDES:
        cmd.extend(["--exclude-module", excl])
    for hidden in HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", hidden])
    for data in add_data:
        cmd.extend(["--add-data", data])
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(entry)
    return cmd


def main() -> int:
    ico_path = ensure_ico_file(ASSETS / "app_icon.ico")
    PAYLOAD_DIR.mkdir(parents=True, exist_ok=True)
    DIST.mkdir(parents=True, exist_ok=True)
    print(f"Generated icon: {ico_path}")

    # 1. Build versioned standalone desktop app into build/payload-v<version>/ (does NOT touch dist/ old files)
    run_step(
        build_pyinstaller_cmd(
            distpath=str(PAYLOAD_DIR),
            name="AIDownloadOrganizer",
            icon=str(ico_path),
            add_data=[f"{ROOT / 'ui' / 'dashboard.html'};ui"],
            entry="app_gui.py",
        ),
        f"Building AIDownloadOrganizer.exe (v{APP_VERSION})",
    )

    app_exe = PAYLOAD_DIR / APP_EXE_NAME
    if not app_exe.exists():
        raise FileNotFoundError(f"Expected built app at {app_exe}")

    setup_name = f"AI-Download-Organizer-Setup-v{APP_VERSION}"

    # 2. Build versioned Setup Wizard installer into dist/AI-Download-Organizer-Setup-v<version>.exe
    run_step(
        build_pyinstaller_cmd(
            distpath=str(DIST),
            name=setup_name,
            icon=str(ico_path),
            add_data=[f"{app_exe};payload"],
            entry="installer.py",
        ),
        f"Building {setup_name}.exe",
    )

    setup_exe = DIST / f"{setup_name}.exe"
    print("\n" + "=" * 60)
    print(f"BUILD COMPLETE (v{APP_VERSION})!")
    print(f"Setup EXE : {setup_exe} ({setup_exe.stat().st_size / (1024*1024):.1f} MB)")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
