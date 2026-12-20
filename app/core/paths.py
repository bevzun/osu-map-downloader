"""Filesystem locations: bundled resources, per-user data dir, osu! Songs folder."""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "OsuMapDownloader"
APP_TITLE = "osu! Map Downloader"
APP_VERSION = "0.4.9"
APP_AUTHOR = "bevzun"
APP_REPO_URL = "https://github.com/bevzun/osu-map-downloader"
APP_CHANGELOG_URLS = {
    "uk": f"{APP_REPO_URL}/blob/main/CHANGELOG.md",
    "en": f"{APP_REPO_URL}/blob/main/CHANGELOG.en.md",
    "ru": f"{APP_REPO_URL}/blob/main/CHANGELOG.ru.md",
}
APP_CHANGELOG_URL = APP_CHANGELOG_URLS["uk"]
APP_COPYRIGHT = "Copyright (c) 2026 bevzun. All rights reserved."


def is_compiled() -> bool:
    """True when running from a frozen PyInstaller or compiled Nuitka executable."""
    return bool(getattr(sys, "frozen", False)) or ("__compiled__" in globals())


def resource_dir() -> Path:
    """Folder with bundled files (web UI, default list). Works in dev, PyInstaller, and Nuitka."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """Per-user writable folder: settings, caches, download state."""
    base = os.environ.get("APPDATA") or str(Path.home())
    p = Path(base) / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def _osu_dir_from_registry() -> Path | None:
    try:
        import winreg
    except ImportError:
        return None
    for key in (r"osu!\shell\open\command", r"osu\shell\open\command"):
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, key) as k:
                cmd, _ = winreg.QueryValueEx(k, "")
        except OSError:
            continue
        exe = cmd.split('"')[1] if cmd.startswith('"') else cmd.split(" ")[0]
        d = Path(exe).parent
        if (d / "Songs").is_dir():
            return d
    return None


def detect_songs_dir() -> Path | None:
    """Best guess for the osu! (stable) Songs folder, or None if osu! is not found."""
    candidates: list[Path] = []
    reg = _osu_dir_from_registry()
    if reg:
        candidates.append(reg / "Songs")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "osu!" / "Songs")
    for drive in "CDEFG":
        candidates.append(Path(f"{drive}:/osu!/Songs"))
        candidates.append(Path(f"{drive}:/Games/osu!/Songs"))
    for c in candidates:
        if c.is_dir():
            return c
    return None


def _is_osu_lazer_dir(d: Path) -> bool:
    """Return True when a directory belongs to osu!lazer rather than osu! stable."""
    return "lazer" in str(d).lower() or (d / "osu.Game.dll").is_file()


def detect_osu_stable_exe(songs_dir: str | Path | None = None) -> Path | None:
    """Locate osu!.exe for osu! (stable), skipping any osu!lazer installation."""
    candidates: list[Path] = []
    if songs_dir:
        candidates.append(Path(songs_dir).parent / "osu!.exe")
    reg = _osu_dir_from_registry()
    if reg:
        candidates.append(reg / "osu!.exe")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "osu!" / "osu!.exe")
    for drive in "CDEFG":
        candidates.append(Path(f"{drive}:/osu!/osu!.exe"))
        candidates.append(Path(f"{drive}:/Games/osu!/osu!.exe"))
    for c in candidates:
        if c.is_file() and not _is_osu_lazer_dir(c.parent):
            return c
    return None


def has_osu_protocol() -> bool:
    """Return True when the osu:// URI scheme is registered on Windows."""
    if sys.platform != "win32":
        return False
    try:
        import winreg
    except ImportError:
        return False
    for key in (r"osu\shell\open\command", r"osu!\shell\open\command"):
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, key) as k:
                cmd, _ = winreg.QueryValueEx(k, "")
            if str(cmd or "").strip():
                return True
        except OSError:
            continue
    return False
