"""osu! Map Downloader: desktop entry point (pywebview window + Python API for the web UI)."""
from __future__ import annotations

import ctypes
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import webview  # noqa: E402

from core.analysis_store import AnalysisStore, get_or_extract  # noqa: E402
from core.beatmap_features import (  # noqa: E402
    ANALYZER_VERSION,
    canonical_mods_str,
    extract_beatmap_features,
    extract_features_and_style,
)
from core.collections import collection_db_path, is_osu_running, read_collection_db, update_osu_collection  # noqa: E402
from core.downloader import Downloader, DownloadState, open_osu_uri  # noqa: E402
from core.library import Library, MetaCache, read_json_gz, write_json_gz  # noqa: E402
from core.local_library import osu_db_path, scan_local_sets  # noqa: E402
from core.osu_api import ApiError, OsuApi  # noqa: E402
from core.paths import (  # noqa: E402
    APP_AUTHOR,
    APP_CHANGELOG_URL,
    APP_CHANGELOG_URLS,
    APP_COPYRIGHT,
    APP_REPO_URL,
    APP_TITLE,
    APP_VERSION,
    data_dir,
    detect_osu_stable_exe,
    detect_songs_dir,
    has_osu_protocol,
    is_compiled,
    resource_dir,
)
from core.pp_calc import PPCalculator, calc_sr_from_bytes, sr_mods_key  # noqa: E402
from core.settings import Settings  # noqa: E402
from core.songs import scan_have  # noqa: E402
from core.updater import Updater  # noqa: E402

_SET_ID_DIR_RE = re.compile(r"^(\d+)(?:\s|$)")


def _copy_text_to_clipboard(text: str) -> bool:
    """Copy Unicode text to the Windows clipboard using safe 64-bit ctypes calls."""
    if sys.platform != "win32":
        return False
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.03)
    if not opened:
        return False
    try:
        if not user32.EmptyClipboard():
            return False
        raw = (str(text) + "\0").encode("utf-16-le")
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            kernel32.GlobalFree(hmem)
            return False
        try:
            ctypes.memmove(ptr, raw, len(raw))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            return False
        return True
    finally:
        user32.CloseClipboard()


def _is_osu_stable_exe_path(exe_path: Path) -> bool:
    """Return True when exe_path points to osu! stable rather than osu!lazer."""
    return (
        exe_path.name.lower() == "osu!.exe"
        and "lazer" not in str(exe_path).lower()
        and not (exe_path.parent / "osu.Game.dll").is_file()
    )


def _focus_osu_stable_window() -> bool:
    """Restore (if minimized) and bring the running osu! (stable) window to the foreground."""
    if sys.platform != "win32":
        return False
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    ENUM_CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [ENUM_CB, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    GW_OWNER = 4
    SW_SHOW = 5
    SW_RESTORE = 9
    target_hwnd: list[int] = []

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindow(hwnd, GW_OWNER):
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return True
        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not hproc:
            return True
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                if _is_osu_stable_exe_path(Path(buf.value)):
                    target_hwnd.append(hwnd)
                    return False
        finally:
            kernel32.CloseHandle(hproc)
        return True

    user32.EnumWindows(ENUM_CB(_cb), 0)
    if not target_hwnd:
        return False
    hwnd = target_hwnd[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.BringWindowToTop(hwnd)
    ok = bool(user32.SetForegroundWindow(hwnd))
    if not ok:
        fg_hwnd = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        cur_tid = kernel32.GetCurrentThreadId()
        target_tid = user32.GetWindowThreadProcessId(hwnd, None)
        attached_fg = False
        attached_target = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if target_tid and target_tid != cur_tid and target_tid != fg_tid:
                attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
            user32.ShowWindow(hwnd, SW_RESTORE if user32.IsIconic(hwnd) else SW_SHOW)
            user32.BringWindowToTop(hwnd)
            ok = bool(user32.SetForegroundWindow(hwnd))
        finally:
            if attached_target:
                user32.AttachThreadInput(cur_tid, target_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
    return bool(ok)


def _launch_osu_stable(songs_dir: str | None) -> bool:
    """Launch osu!.exe (stable) when it is not already running."""
    if sys.platform != "win32":
        return False
    exe = detect_osu_stable_exe(songs_dir)
    if exe is None:
        return False
    try:
        subprocess.Popen([str(exe)], cwd=str(exe.parent), close_fds=True)
        return True
    except OSError:
        return False


def _build_osu_search_query(set_obj: dict, beatmap_id: int = 0) -> str:
    """Build a concise osu! Song Select search string for a map title or specific diff."""
    title = str(set_obj.get("title") or "").strip()
    artist = str(set_obj.get("artist") or "").strip()
    base = re.sub(r"\s+", " ", title or artist).strip()
    if not base:
        return ""
    if beatmap_id > 0:
        diff_ver = ""
        for d in set_obj.get("diffs") or []:
            try:
                if int(d.get("id") or 0) == beatmap_id:
                    diff_ver = re.sub(r"\s+", " ", str(d.get("v") or "")).strip()
                    break
            except (TypeError, ValueError):
                continue
        if diff_ver and diff_ver.lower() not in base.lower():
            return re.sub(r"\s+", " ", f"{base} {diff_ver}").strip()
    return base


def _index_songs_dirs(songs_dir: str | None) -> dict[int, list[Path]]:
    """Map beatmapset IDs to directories inside osu!/Songs in a single os.scandir pass."""
    out: dict[int, list[Path]] = {}
    if not songs_dir:
        return out
    root = Path(songs_dir)
    if not root.is_dir():
        return out
    try:
        with os.scandir(root) as it:
            for e in it:
                if e.is_dir():
                    m = _SET_ID_DIR_RE.match(e.name)
                    if m:
                        out.setdefault(int(m.group(1)), []).append(Path(e.path))
    except OSError:
        pass
    return out

PLAYER_CACHE_HOURS = 24


def _trim_entry(e: dict) -> dict:
    b, s = e.get("beatmap") or {}, e.get("beatmapset") or {}
    return {
        "count": e.get("count", 0),
        "beatmap": {k: b.get(k) for k in ("id", "beatmapset_id", "version", "mode", "difficulty_rating", "total_length", "status")},
        "beatmapset": {k: s.get(k) for k in ("id", "artist", "title", "creator", "status", "video")},
    }


class Api:
    """Every public method is callable from JavaScript as window.pywebview.api.<name>(...)."""

    def __init__(self):
        self._window = None
        self._settings = Settings()
        self._cache = MetaCache()
        self._lib = Library(self._cache)
        self._local_lib = Library(self._cache, style_cache=self._lib.style_cache)
        self._style_lib = self._lib
        self._state = DownloadState()
        self._dl = Downloader(self._state)
        self._pp = PPCalculator()
        self._analysis_store = AnalysisStore(data_dir() / "analysis_v2.sqlite")
        self._have: set[int] = set()
        self._failed_import: set[int] = set()
        self._local_scan_lock = threading.Lock()
        self._local_scan_busy = False
        self._local_scan_sig = None
        self._local_scan_gen = 0
        self._load = {"busy": False, "stage": "", "n": 0, "error": "", "detail": ""}
        self._load_stop = threading.Event()
        self._size_stop = threading.Event()
        self._size_thread: threading.Thread | None = None
        self._style_stop = threading.Event()
        self._style_thread: threading.Thread | None = None
        self._bae_stop = threading.Event()
        self._bae_thread: threading.Thread | None = None
        self._bae_lock = threading.Lock()
        self._bae_run_id = 0
        self._bae_done = 0
        self._bae_total = 0
        self._local_bae_stop = threading.Event()
        self._local_bae_thread: threading.Thread | None = None
        self._sr_lock = threading.Lock()
        self._sr_stop = threading.Event()
        self._sr_thread: threading.Thread | None = None
        self._sr_run_id = 0
        self._sr_version = 0
        self._query_epoch_lock = threading.Lock()
        self._query_epoch = 0
        self._last_ui_activity = 0.0
        self._songs_dir_lock = threading.Lock()
        self._songs_dir_index_cache: tuple[str, dict[int, list[Path]]] | None = None
        self._last_dl_ids: set[int] = set()
        self._auto_col_result: dict | None = None
        self._updater = Updater()
        self._api_obj = None
        self._refresh_api()
        if not self._settings.get("songs_dir"):
            d = detect_songs_dir()
            if d:
                self._settings.set(songs_dir=str(d))
        self.rescan_songs()
        try:
            self._lib.load_default()
            self._start_local_library_scan(force=True)
            self._start_local_style_scan()
            self._start_local_bae_scan()
        except Exception:
            traceback.print_exc()
        if self._settings.get("check_updates", True):
            self._updater.check_async(manual=False)

    # ---------------------------------------------------------- helpers
    def _refresh_api(self):
        if self._settings.has_credentials():
            self._api_obj = OsuApi(self._settings.get("client_id"), self._settings.client_secret)
        else:
            self._api_obj = None
        self._lib.api = self._api_obj

    def _blocked(self) -> set[int]:
        return self._state.skipped() | self._failed_import

    def _songs_dir(self) -> str:
        return self._settings.get("songs_dir") or ""

    def _touch_ui_activity(self) -> None:
        self._last_ui_activity = time.monotonic()

    def _yield_if_ui_active(self) -> None:
        if (time.monotonic() - self._last_ui_activity) < 1.2:
            time.sleep(0.05)

    def _get_songs_dir_index(self) -> dict[int, list[Path]]:
        songs_dir = self._songs_dir()
        if not songs_dir:
            return {}
        with self._songs_dir_lock:
            cached = self._songs_dir_index_cache
            if cached is not None and cached[0] == songs_dir:
                return cached[1]
        built = _index_songs_dirs(songs_dir)
        with self._songs_dir_lock:
            self._songs_dir_index_cache = (songs_dir, built)
        return built

    def _start_local_library_scan(self, force: bool = False):
        """Scan osu!.db + Songs folder into self._local_lib in the background."""
        songs_dir = self._songs_dir()
        db_file = osu_db_path(songs_dir)
        db_sig = None
        if db_file and db_file.is_file():
            try:
                st = db_file.stat()
                db_sig = (int(st.st_mtime_ns), int(st.st_size))
            except OSError:
                db_sig = None
        sig = (songs_dir, db_sig, len(self._have))
        with self._local_scan_lock:
            if not force and sig == self._local_scan_sig:
                return
            self._local_scan_gen += 1
            gen = self._local_scan_gen
            self._local_scan_busy = True

        with self._lib.lock:
            src_snap = {sid: dict(s) for sid, s in self._lib.sets.items()}

        def worker():
            try:
                local_sets = scan_local_sets(songs_dir, meta_cache=self._cache, source_sets=src_snap)
                with self._local_scan_lock:
                    if gen != self._local_scan_gen:
                        return
                with self._local_lib.lock:
                    self._local_lib.style_cache.absorb(local_sets.values())
                    self._local_lib.sets = local_sets
                    self._local_lib._rebuild_bid_index()
                    self._local_lib.version += 1
                with self._local_scan_lock:
                    if gen == self._local_scan_gen:
                        self._local_scan_sig = sig
                        self._local_scan_busy = False
            except Exception:
                traceback.print_exc()
                with self._local_scan_lock:
                    if gen == self._local_scan_gen:
                        self._local_scan_busy = False

        threading.Thread(target=worker, daemon=True).start()

    def _find_set_snapshot(self, sid: int, prefer_local: bool = False) -> dict | None:
        libs = (self._local_lib, self._lib) if prefer_local else (self._lib, self._local_lib)
        for lib in libs:
            with lib.lock:
                s = lib.sets.get(sid)
                if s is not None:
                    snap = {
                        "id": s["id"],
                        "title": s.get("title", ""),
                        "artist": s.get("artist", ""),
                        "creator": s.get("creator", ""),
                        "status": s.get("status", "graveyard"),
                        "diffs": [dict(d) for d in (s.get("diffs") or [])],
                    }
                    if s.get("folder"):
                        snap["folder"] = s["folder"]
                    return snap
        return None

    def _start_local_style_scan(self):
        self._lib.start_local_style_scan(self._pp, self._songs_dir(), yield_fn=self._yield_if_ui_active)

    def _start_local_bae_scan(self):
        """Index installed Songs/ & osu_cache/ into analysis_v2.sqlite with zero network traffic."""
        self._local_bae_stop.set()
        songs_dir = self._songs_dir()
        existing = self._analysis_store.analyzed_diff_ids(mods="NM", analyzer_version=ANALYZER_VERSION)
        with self._lib.lock:
            todo = [
                (int(sid), int(d["id"]), d.get("v", ""))
                for sid, s in self._lib.sets.items()
                for d in s.get("diffs") or []
                if d.get("m") == 0 and d.get("id") and int(d["id"]) not in existing
            ]
        if not todo:
            return
        stop = self._local_bae_stop = threading.Event()

        def coordinator():
            set_dirs_by_id = self._get_songs_dir_index()
            cached_bids: set[int] = set()
            cache_dir = data_dir() / "osu_cache"
            if cache_dir.is_dir():
                try:
                    with os.scandir(cache_dir) as it:
                        for e in it:
                            if e.is_file() and e.name.endswith(".osu"):
                                stem = e.name[:-4]
                                if stem.isdigit():
                                    cached_bids.add(int(stem))
                except OSError:
                    pass
            local_todo = [item for item in todo if item[0] in set_dirs_by_id or item[1] in cached_bids]
            if not local_todo:
                return

            work_q: queue.Queue[tuple[int, int, str]] = queue.Queue()
            for item in local_todo:
                work_q.put(item)
            batch_lock = threading.Lock()
            pending: list[dict] = []
            updated = 0

            def worker():
                nonlocal updated
                while not stop.is_set():
                    self._yield_if_ui_active()
                    if stop.is_set():
                        return
                    try:
                        sid, bid, ver = work_q.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        raw = self._pp.get_osu_bytes(sid, bid, ver, None, fetch_remote=False)
                    except OSError:
                        return
                    if raw is None and sid in set_dirs_by_id:
                        raw = self._pp.find_in_set_dirs(set_dirs_by_id[sid], bid, ver)
                        if raw is not None:
                            self._pp._cache_osu_put(bid, raw)
                    if raw is None:
                        continue
                    try:
                        rec = extract_beatmap_features(raw, difficulty_id=bid, set_id=sid, mods="NM")
                    except Exception:
                        continue
                    if rec is None:
                        continue
                    flush_batch: list[dict] | None = None
                    with batch_lock:
                        pending.append(rec)
                        updated += 1
                        if len(pending) >= 40:
                            flush_batch = list(pending)
                            pending.clear()
                    if flush_batch:
                        try:
                            self._analysis_store.put_many(flush_batch)
                            with self._lib.lock:
                                self._lib.version += 1
                        except OSError:
                            return

            cpu_n = os.cpu_count() or 2
            max_local = 1 if cpu_n <= 2 else (2 if cpu_n <= 4 else 4)
            n_workers = min(max_local, len(local_todo))
            workers = [threading.Thread(target=worker, daemon=True) for _ in range(n_workers)]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
            if pending:
                try:
                    self._analysis_store.put_many(pending)
                except OSError:
                    pass
            if updated:
                with self._lib.lock:
                    self._lib.version += 1

        self._local_bae_thread = threading.Thread(target=coordinator, daemon=True)
        self._local_bae_thread.start()

    # ---------------------------------------------------------- init / settings
    def init(self):
        d = self._songs_dir()
        return {
            "version": APP_VERSION,
            "author": APP_AUTHOR,
            "repo_url": APP_REPO_URL,
            "changelog_url": APP_CHANGELOG_URL,
            "changelog_urls": APP_CHANGELOG_URLS,
            "copyright": APP_COPYRIGHT,
            "lang": self._settings.get("lang", "uk") if self._settings.get("lang", "uk") in ("uk", "en", "ru") else "uk",
            "has_key": self._api_obj is not None,
            "client_id": self._settings.get("client_id", ""),
            "songs_dir": d,
            "songs_ok": bool(d) and Path(d).is_dir(),
            "last_player": self._settings.get("last_player", ""),
            "filters": self._settings.get("filters"),
            "auto_collection": bool(self._settings.get("auto_collection", False)),
            "use_osu_direct": bool(self._settings.get("use_osu_direct", False)),
            "osu_protocol_ok": has_osu_protocol(),
            "check_updates": bool(self._settings.get("check_updates", True)),
            "skipped_version": self._settings.get("skipped_version", ""),
            "source": self._lib.source,
            "total_sets": len(self._lib.sets),
            "player_style": self._lib.player_style(),
        }

    def set_lang(self, lang):
        if lang not in ("uk", "en", "ru"):
            lang = "uk"
        self._settings.set(lang=lang)

    def save_filters(self, filters):
        self._settings.set(filters=filters)

    def set_auto_collection(self, enabled):
        self._settings.set(auto_collection=bool(enabled))
        return True

    def set_use_osu_direct(self, enabled):
        self._settings.set(use_osu_direct=bool(enabled))
        return True

    def open_osu_direct(self, set_id, beatmap_id=None):
        """Open osu://b/<beatmap_id> (or osu://s/<set_id>) to trigger osu!direct in-game."""
        try:
            sid = int(set_id or 0)
            bid = int(beatmap_id or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_id"}
        if bid <= 0 and sid > 0:
            snap = self._find_set_snapshot(sid, prefer_local=False)
            if snap:
                diffs = [d for d in (snap.get("diffs") or []) if int(d.get("id") or 0) > 0]
                if diffs:
                    best = max(diffs, key=lambda d: (int(d.get("p") or 0), float(d.get("sr") or 0)))
                    bid = int(best.get("id") or 0)
        if bid <= 0 and sid <= 0:
            return {"ok": False, "error": "invalid_id"}
        if not has_osu_protocol():
            return {"ok": False, "error": "no_protocol"}
        uri = f"osu://b/{bid}" if bid > 0 else f"osu://s/{sid}"
        if not open_osu_uri(uri):
            return {"ok": False, "error": "open_failed"}
        return {"ok": True, "uri": uri, "osu_running": is_osu_running()}

    def set_check_updates(self, enabled):
        self._settings.set(check_updates=bool(enabled))
        return True

    def check_updates(self):
        self._updater.check_sync(manual=True)
        return self._updater.status(self._settings.get("skipped_version", ""))

    def dismiss_update(self, skip_version=False):
        if skip_version:
            st = self._updater.status(self._settings.get("skipped_version", ""))
            if st.get("version"):
                self._settings.set(skipped_version=st["version"])
        self._updater.dismiss()
        return True

    def install_update(self):
        def close_soon():
            if self._window is None:
                return
            def _exit():
                time.sleep(0.25)
                try:
                    self._window.destroy()
                except Exception:
                    pass
                time.sleep(1.5)
                os._exit(0)
            threading.Thread(target=_exit, daemon=True).start()

        return self._updater.start_install(on_ready_to_exit=close_soon)

    def cancel_update(self):
        self._updater.cancel()
        return True

    def save_key(self, client_id, secret):
        client_id, secret = str(client_id or "").strip(), str(secret or "").strip()
        if not client_id.isdigit() or len(secret) < 10:
            return {"ok": False, "error": "format"}
        try:
            OsuApi(client_id, secret).check()
        except ApiError as e:
            return {"ok": False, "error": e.code}
        self._settings.set_credentials(client_id, secret)
        self._refresh_api()
        return {"ok": True}

    def clear_key(self):
        self._settings.set(client_id="", client_secret_enc="")
        self._refresh_api()
        return True

    def choose_folder(self):
        res = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=self._songs_dir() or "")
        if res:
            path = res[0] if isinstance(res, (list, tuple)) else res
            self._settings.set(songs_dir=str(path))
            self.rescan_songs()
            self._start_local_library_scan(force=True)
            self._start_local_style_scan()
            self._start_local_bae_scan()
        return self.init()

    def detect_folder(self):
        d = detect_songs_dir()
        if d:
            self._settings.set(songs_dir=str(d))
            self.rescan_songs()
            self._start_local_library_scan(force=True)
            self._start_local_style_scan()
            self._start_local_bae_scan()
        return self.init()

    def rescan_songs(self):
        with self._songs_dir_lock:
            self._songs_dir_index_cache = None
        self._have, self._failed_import = scan_have(self._songs_dir())
        self._start_local_library_scan(force=False)
        return len(self._have)

    def open_url(self, url):
        if str(url).startswith(("https://osu.ppy.sh/", "https://osu.direct/", "https://github.com/", "https://www.youtube.com/")):
            webbrowser.open(url)

    def open_in_osu(self, set_id, beatmap_id=None):
        """Copy the map title (and optional diff name) and focus or launch osu! stable."""
        try:
            sid = int(set_id or 0)
            bid = int(beatmap_id or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_id"}
        if sid == 0:
            return {"ok": False, "error": "invalid_id"}
        snap = self._find_set_snapshot(sid, prefer_local=False)
        if snap is None:
            return {"ok": False, "error": "not_found"}
        query = _build_osu_search_query(snap, bid)
        if not query:
            return {"ok": False, "error": "not_found"}
        copied = _copy_text_to_clipboard(query)
        focused = _focus_osu_stable_window()
        launched = False if focused else _launch_osu_stable(self._songs_dir())
        return {
            "ok": copied,
            "query": query,
            "copied": copied,
            "focused": focused,
            "launched": launched,
        }

    def open_folder(self):
        d = self._songs_dir()
        if d and Path(d).is_dir():
            os.startfile(d)

    def reset_skipped(self):
        self._state.reset()
        return True

    # ---------------------------------------------------------- sources
    def load_default(self):
        self._load_stop.set()
        self.stop_sizes()
        self.stop_styles()
        self.stop_bae()
        self.stop_sr()
        self._lib.load_default()
        self._start_local_style_scan()
        self._start_local_bae_scan()
        return self._lib.source

    def load_player(self, name, force=False):
        name = str(name or "").strip()
        if not name:
            return {"ok": False, "error": "empty"}
        if self._api_obj is None:
            return {"ok": False, "error": "no_key"}
        if self._load["busy"]:
            return {"ok": False, "error": "busy"}
        self.stop_sizes()
        self.stop_styles()
        self.stop_bae()
        self.stop_sr()
        self._load_stop = threading.Event()
        self._load = {"busy": True, "stage": "user", "n": 0, "error": "", "detail": ""}
        threading.Thread(target=self._load_player, args=(name, force, self._load_stop), daemon=True).start()
        return {"ok": True}

    def _load_player(self, name: str, force: bool, stop: threading.Event):
        api = self._api_obj
        try:
            user = api.user(name)
            if stop.is_set():
                raise ApiError("cancelled")
            uid = user["id"]
            cache_path = data_dir() / "players" / f"{uid}.json.gz"
            entries = None
            if not force and cache_path.exists():
                js = read_json_gz(cache_path)
                if time.time() - js.get("time", 0) < PLAYER_CACHE_HOURS * 3600:
                    entries = js["entries"]
            if entries is None:
                self._load["stage"] = "most_played"
                entries = [_trim_entry(e) for e in api.most_played(uid, on_page=lambda n: self._load.update(n=n), stop=stop)]
                cache_path.parent.mkdir(exist_ok=True)
                write_json_gz(cache_path, {"time": time.time(), "user": {k: user.get(k) for k in ("id", "username", "avatar_url")}, "entries": entries})
            if stop.is_set():
                raise ApiError("cancelled")
            self._lib.load_player(user, entries)
            self._start_local_style_scan()
            self._start_local_bae_scan()
            self._settings.set(last_player=user.get("username", name))
            self._load = {"busy": False, "stage": "done", "n": len(entries), "error": "", "detail": ""}
        except ApiError as e:
            if e.code == "cancelled":
                self._load = {"busy": False, "stage": "", "n": 0, "error": "", "detail": ""}
            else:
                self._load = {"busy": False, "stage": "error", "n": 0, "error": e.code, "detail": str(e)}
        except Exception as e:
            traceback.print_exc()
            self._load = {"busy": False, "stage": "error", "n": 0, "error": "unknown", "detail": str(e)}

    def _bae_lookup_for_filters(self, filters) -> tuple[dict[int, tuple] | None, set[int]]:
        f = self._lib.parse_filters(filters)
        mods_str = f["mods"]
        nm_index = self._analysis_store.get_compact_index(mods="NM", analyzer_version=ANALYZER_VERSION)
        mod_index: dict[int, tuple] | None = None
        if mods_str == "NM":
            analyzed_ids = set(nm_index)
        else:
            mod_index = self._analysis_store.get_compact_index(mods=mods_str, analyzer_version=ANALYZER_VERSION)
            analyzed_ids = set(nm_index) | set(mod_index) if mod_index else set(nm_index)
        need_lookup = bool(
            f["patterns"]
            or f["bpm"][0] is not None or f["bpm"][1] is not None
            or f["ar"][0] is not None or f["ar"][1] is not None
        )
        if not need_lookup:
            return None, analyzed_ids
        if mods_str != "NM" and mod_index:
            merged = dict(nm_index)
            merged.update(mod_index)
            return merged, analyzed_ids
        return nm_index, analyzed_ids

    def _mod_sr_map_for_filters(self, filters) -> dict[int, float] | None:
        sr_key, _ = sr_mods_key((filters or {}).get("mods"))
        if sr_key == "NM":
            return None
        return self._analysis_store.get_all_mod_stars(sr_key)

    # ---------------------------------------------------------- data
    def query(self, filters, sort="plays", offset=0, limit=60, req_seq=None):
        self._touch_ui_activity()
        with self._query_epoch_lock:
            self._query_epoch += 1
            my_epoch = self._query_epoch
        bae_lookup, bae_analyzed_ids = self._bae_lookup_for_filters(filters)
        if self._query_epoch != my_epoch:
            return {"stale": True, "req_seq": req_seq}
        mod_sr_map = self._mod_sr_map_for_filters(filters)
        if self._query_epoch != my_epoch:
            return {"stale": True, "req_seq": req_seq}

        cancel_cb = lambda: self._query_epoch != my_epoch
        raw_f = dict(filters or {})
        raw_view = str(raw_f.get("view") or "all").lower()
        local_f = dict(raw_f, view="all", played_only=False, min_plays=0)

        if raw_view == "local":
            only_in_pack = bool(raw_f.get("only_in_pack"))
            with self._lib.lock:
                pack_plays = {sid: int(s.get("plays", 0) or 0) for sid, s in self._lib.sets.items()}
                pack_total_sets = len(self._lib.sets)
                pack_version = self._lib.version
            pack_ids = set(pack_plays)
            with self._local_lib.lock:
                local_have = set(self._local_lib.sets)
                local_total = len(self._local_lib.sets)
                local_ver = self._local_lib.version
            res = self._local_lib.query(
                local_f,
                local_have,
                frozenset(),
                sort,
                int(offset),
                int(limit),
                bae_lookup=bae_lookup,
                bae_analyzed_ids=bae_analyzed_ids,
                mod_sr_map=mod_sr_map,
                cancel_check=cancel_cb,
                only_ids=(pack_ids if only_in_pack else None),
            )
            if not isinstance(res, dict) or res.get("stale"):
                if isinstance(res, dict) and req_seq is not None:
                    res["req_seq"] = req_seq
                return res
            for it in res.get("items") or []:
                in_pack = it["id"] in pack_plays
                it["in_pack"] = in_pack
                if in_pack and pack_plays[it["id"]] > 0:
                    it["pack_plays"] = pack_plays[it["id"]]

            pack_counts = self._lib.count_matches(
                raw_f,
                self._have,
                self._blocked() - self._have,
                bae_lookup=bae_lookup,
                mod_sr_map=mod_sr_map,
                cancel_check=cancel_cb,
            )
            if pack_counts is None:
                return {"stale": True, "req_seq": req_seq}

            if only_in_pack:
                local_all = self._local_lib.count_matches(
                    local_f,
                    local_have,
                    bae_lookup=bae_lookup,
                    mod_sr_map=mod_sr_map,
                    cancel_check=cancel_cb,
                )
                if local_all is None:
                    return {"stale": True, "req_seq": req_seq}
                local_count = local_all["matched"]
            else:
                local_count = res["matched"]

            res["view"] = "local"
            res["version"] = pack_version
            res["total_sets"] = pack_total_sets
            res["matched"] = pack_counts["matched"]
            res["have"] = pack_counts["have"]
            res["blocked"] = pack_counts["blocked"]
            res["count"] = pack_counts["count"]
            res["size"] = pack_counts["size"]
            res["size_exact"] = pack_counts["size_exact"]
            res["local_count"] = local_count
            res["local_total"] = local_total
            res["local_scanning"] = self._local_scan_busy
            res["local_version"] = local_ver
        else:
            res = self._lib.query(
                raw_f,
                self._have,
                self._blocked() - self._have,
                sort,
                int(offset),
                int(limit),
                bae_lookup=bae_lookup,
                bae_analyzed_ids=bae_analyzed_ids,
                mod_sr_map=mod_sr_map,
                cancel_check=cancel_cb,
            )
            if isinstance(res, dict) and not res.get("stale"):
                local_counts = self._local_lib.count_matches(
                    local_f,
                    set(),
                    bae_lookup=bae_lookup,
                    mod_sr_map=mod_sr_map,
                    cancel_check=cancel_cb,
                )
                if local_counts is None:
                    return {"stale": True, "req_seq": req_seq}
                with self._local_lib.lock:
                    local_total = len(self._local_lib.sets)
                    local_ver = self._local_lib.version
                res["local_count"] = local_counts["matched"]
                res["local_total"] = local_total
                res["local_scanning"] = self._local_scan_busy
                res["local_version"] = local_ver

        if isinstance(res, dict) and req_seq is not None:
            res["req_seq"] = req_seq
        return res

    def set_details(self, set_id, mods=None, filters=None, show_all=False):
        try:
            sid = int(set_id)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_id"}
        is_local = str((filters or {}).get("view") or "").lower() == "local"
        snap = self._find_set_snapshot(sid, prefer_local=is_local)
        if snap is None:
            return {"ok": False, "error": "not_found"}
        total_diffs = len(snap["diffs"])
        diff_ok_fn = None
        if filters is not None:
            eff_filters = dict(filters, view="all", played_only=False, min_plays=0) if is_local else filters
            target_lib = self._local_lib if is_local else self._lib
            bae_lookup, _ = self._bae_lookup_for_filters(eff_filters)
            mod_sr_map = self._mod_sr_map_for_filters(eff_filters)
            parsed = target_lib.parse_filters(eff_filters)
            cand = target_lib._candidate_diffs(snap, parsed)
            cand_ids = {d.get("id") for d in cand}
            diff_ok_fn = lambda d: (d.get("id") in cand_ids) and target_lib._diff_ok(
                d, parsed, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map
            )
            if not show_all:
                filtered = target_lib.matching_diffs(snap, parsed, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map)
                if filtered:
                    snap["diffs"] = filtered
        norm_mods, diffs = self._pp.calculate_set(snap, mods or [], songs_dir=self._songs_dir(), diff_ok_fn=diff_ok_fn)
        mods_str = canonical_mods_str(norm_mods)[0]
        sr_key, _ = sr_mods_key(norm_mods)
        if sr_key != "NM":
            sr_entries = [
                (int(d["id"]), sr_key, float(d["sr"]))
                for d in diffs
                if d.get("id") and not d.get("error") and d.get("sr") is not None
            ]
            if sr_entries:
                self._analysis_store.put_mod_stars(sr_entries)
        if not norm_mods:
            saved_any = False
            for d in diffs:
                st = d.get("style")
                if d.get("id") and isinstance(st, dict):
                    self._lib.put_style(int(d["id"]), [st["aim"], st["stream"], st["tech"]], save=False)
                    saved_any = True
            if saved_any:
                self._lib.style_cache.save()
        for d in diffs:
            if d.get("m") != 0 or d.get("error") or not d.get("id"):
                continue
            bid = int(d["id"])
            raw = self._pp.get_osu_bytes(snap["id"], bid, d.get("v", ""), self._songs_dir(), fetch_remote=False)
            if raw is not None:
                rec, _ = get_or_extract(self._analysis_store, raw, difficulty_id=bid, set_id=snap["id"], mods=norm_mods)
            else:
                rec = self._analysis_store.get_latest(bid, mods=mods_str, analyzer_version=ANALYZER_VERSION)
            if rec is not None:
                d["bae"] = {
                    "mods": rec["mods"],
                    "patterns": rec["patterns"],
                    "attributes": rec["attributes"],
                }
        return {
            "ok": True,
            "id": snap["id"],
            "status": snap["status"],
            "mods": norm_mods,
            "diffs": diffs,
            "total_diffs": total_diffs,
            "show_all": bool(show_all),
        }

    def status(self):
        with self._bae_lock:
            bae_done = self._bae_done
            bae_total = self._bae_total
            bae_running = bool(self._bae_thread and self._bae_thread.is_alive())
        with self._sr_lock:
            sr_version = self._sr_version
        style_lib = getattr(self, "_style_lib", self._lib)
        with self._local_lib.lock:
            local_total = len(self._local_lib.sets)
            local_version = self._local_lib.version
        return {
            "version": self._lib.version,
            "local_version": local_version,
            "local_scanning": self._local_scan_busy,
            "local_total": local_total,
            "sr_version": sr_version,
            "source": self._lib.source,
            "load": self._load,
            "enrich": {"done": self._lib.enrich_done, "total": self._lib.enrich_total},
            "sizes": {"done": self._lib.size_done, "total": self._lib.size_total,
                      "running": bool(self._size_thread and self._size_thread.is_alive())},
            "styles": {"done": style_lib.style_done, "total": style_lib.style_total,
                       "running": bool(self._style_thread and self._style_thread.is_alive())},
            "bae": {"done": bae_done, "total": bae_total, "running": bae_running},
            "player_style": self._lib.player_style(),
            "download": self._dl.progress(),
            "auto_collection": self._auto_col_result,
            "last_dl_count": len(self._last_dl_ids),
            "update": self._updater.status(self._settings.get("skipped_version", "")),
        }

    def analyze_bae(self, filters=None, mods=None, limit=0, only_missing=False, primary_only=False):
        raw_f = dict(filters or {})
        is_local = str(raw_f.get("view") or "").lower() == "local"
        eff_raw = dict(raw_f, view="all", played_only=False, min_plays=0) if is_local else raw_f
        target_lib = self._local_lib if is_local else self._lib
        f = target_lib.parse_filters(eff_raw)
        # Analyze and store under NM once; all mod filters derive BPM/AR from NM automatically.
        target_mods = "NM"
        # Scan base-matching sets (without active BPM/AR/pattern constraints) so users can populate unanalyzed maps
        cov_f = dict(f, bpm=[None, None], ar=[None, None], patterns=set())
        mod_sr_map = self._mod_sr_map_for_filters(eff_raw)
        existing = self._analysis_store.analyzed_diff_ids(mods=target_mods, analyzer_version=ANALYZER_VERSION)
        have = set(self._local_lib.sets) if is_local else set(self._have)
        blocked = set() if is_local else (self._blocked() - have)

        def _is_analyzed(d: dict) -> bool:
            bid = d.get("id")
            if not bid:
                return True
            if int(bid) in existing:
                return True
            return isinstance(d.get("bf"), (list, tuple)) and len(d["bf"]) >= 3

        def _primary_diffs(sets_seq: list[dict], seen_bids: set[int]) -> list[tuple[int, int, str]]:
            out: list[tuple[int, int, str]] = []
            for s in sets_seq:
                sid = int(s["id"])
                osu_cand = [
                    d for d in self._lib.base_matching_diffs(s, cov_f, mod_sr_map=mod_sr_map)
                    if d.get("m") == 0 and d.get("id")
                ]
                if not osu_cand or any(_is_analyzed(d) for d in osu_cand):
                    continue
                osu_cand.sort(key=lambda d: (-int(d.get("p", 0) or 0), -float(d.get("sr", 0) or 0), int(d["id"])))
                top = osu_cand[0]
                bid = int(top["id"])
                if bid not in seen_bids:
                    seen_bids.add(bid)
                    out.append((sid, bid, top.get("v", "")))
            return out

        def _round_robin_diffs(sets_seq: list[dict], seen_bids: set[int]) -> list[tuple[int, int, str]]:
            buckets: list[list[tuple[int, int, str]]] = []
            for s in sets_seq:
                sid = int(s["id"])
                cand = [
                    d for d in self._lib.base_matching_diffs(s, cov_f, mod_sr_map=mod_sr_map)
                    if d.get("m") == 0 and d.get("id") and not _is_analyzed(d)
                ]
                if not cand:
                    continue
                cand.sort(key=lambda d: (-int(d.get("p", 0) or 0), -float(d.get("sr", 0) or 0), int(d["id"])))
                buckets.append([(sid, int(d["id"]), d.get("v", "")) for d in cand])
            out: list[tuple[int, int, str]] = []
            idx = 0
            while True:
                added = False
                for bucket in buckets:
                    if idx < len(bucket):
                        sid, bid, ver = bucket[idx]
                        if bid not in seen_bids:
                            seen_bids.add(bid)
                            out.append((sid, bid, ver))
                        added = True
                if not added:
                    break
                idx += 1
            return out

        with target_lib.lock:
            base_matched = [
                s for s in target_lib.sets.values()
                if target_lib.matches_base(s, cov_f, mod_sr_map=mod_sr_map) and int(s["id"]) not in blocked
            ]
            ordered = sorted(base_matched, key=target_lib._sort_key_fn("plays", lambda s: target_lib._candidate_diffs(s, cov_f)))
            missing_sets = [s for s in ordered if int(s["id"]) not in have]
            have_sets = [s for s in ordered if int(s["id"]) in have]
            seen: set[int] = set()
            skip_have_flag = False if is_local else f["skip_have"]
            if primary_only:
                primary_target = (
                    missing_sets if (only_missing and skip_have_flag)
                    else (missing_sets + have_sets if skip_have_flag else ordered)
                )
                todo = _primary_diffs(primary_target, seen)
                if not todo:
                    if only_missing and skip_have_flag:
                        todo = _round_robin_diffs(missing_sets, seen)
                    elif skip_have_flag:
                        todo = _round_robin_diffs(missing_sets, seen) + _round_robin_diffs(have_sets, seen)
                    else:
                        todo = _round_robin_diffs(ordered, seen)
            else:
                if only_missing and skip_have_flag:
                    todo = _round_robin_diffs(missing_sets, seen)
                elif skip_have_flag:
                    todo = _round_robin_diffs(missing_sets, seen) + _round_robin_diffs(have_sets, seen)
                else:
                    todo = _round_robin_diffs(ordered, seen)

        if limit is not None and int(limit) > 0:
            todo = todo[: int(limit)]

        with self._bae_lock:
            prev_thread = self._bae_thread
            self._bae_stop.set()
            self._bae_run_id += 1
            run_id = self._bae_run_id
            self._bae_total = len(todo)
            self._bae_done = 0
            if not todo:
                self._bae_thread = None
                return 0
            self._bae_stop = threading.Event()
            stop = self._bae_stop

        if prev_thread and prev_thread.is_alive():
            prev_thread.join(timeout=2)

        songs = self._songs_dir()
        need_songs_index = any(sid in have for sid, _, _ in todo)

        def coordinator():
            set_dirs_by_id = self._get_songs_dir_index() if need_songs_index else {}
            work_q: queue.Queue[tuple[int, int, str]] = queue.Queue()
            for item in todo:
                work_q.put(item)
            rec_lock = threading.Lock()
            pending_records: list[dict] = []
            styles_added = 0

            def _flush_records(records: list[dict]):
                if not records:
                    return
                try:
                    self._analysis_store.put_many(records)
                except OSError:
                    return
                with self._bae_lock:
                    if run_id == self._bae_run_id:
                        with self._lib.lock:
                            self._lib.version += 1
                        with self._local_lib.lock:
                            self._local_lib.version += 1

            def worker():
                nonlocal styles_added
                while not stop.is_set():
                    try:
                        sid, bid, ver = work_q.get_nowait()
                    except queue.Empty:
                        return
                    if sid in have:
                        raw = self._pp.get_osu_bytes(sid, bid, ver, None, fetch_remote=False)
                        if raw is None and sid in set_dirs_by_id:
                            raw = self._pp.find_in_set_dirs(set_dirs_by_id[sid], bid, ver)
                            if raw is not None:
                                self._pp._cache_osu_put(bid, raw)
                        if raw is None:
                            raw = self._pp.get_osu_bytes(
                                sid, bid, ver, None, fetch_remote=True, save_disk=False, stop=stop, balanced=True
                            )
                    else:
                        raw = self._pp.get_osu_bytes(
                            sid, bid, ver, None, fetch_remote=True, save_disk=False, stop=stop, balanced=True
                        )

                    rec = None
                    style = None
                    if raw is not None and not stop.is_set():
                        want_style = self._lib.style_cache.get(bid) is None
                        rec, style = extract_features_and_style(
                            raw, difficulty_id=bid, set_id=sid, mods=target_mods, compute_style=want_style
                        )
                        if style is not None:
                            self._lib.put_style(bid, style, save=False, bump_version=False)

                    flush_batch: list[dict] | None = None
                    save_styles_now = False
                    with self._bae_lock:
                        if run_id == self._bae_run_id:
                            self._bae_done += 1
                            done_n = self._bae_done
                        else:
                            done_n = 0
                    with rec_lock:
                        if rec is not None:
                            pending_records.append(rec)
                        if style is not None:
                            styles_added += 1
                            if styles_added % 40 == 0:
                                save_styles_now = True
                        thresh = 10 if done_n <= 30 else 20
                        if len(pending_records) >= thresh:
                            flush_batch = list(pending_records)
                            pending_records.clear()

                    if save_styles_now:
                        self._lib.style_cache.save()
                    if flush_batch:
                        _flush_records(flush_batch)

            n_workers = min(6, len(todo))
            workers = [threading.Thread(target=worker, daemon=True) for _ in range(n_workers)]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
            with rec_lock:
                rem = list(pending_records)
                pending_records.clear()
            if rem:
                _flush_records(rem)
            if styles_added:
                self._lib.style_cache.save()
            with self._bae_lock:
                if run_id == self._bae_run_id:
                    with self._lib.lock:
                        self._lib.version += 1

        t = threading.Thread(target=coordinator, daemon=True)
        with self._bae_lock:
            if run_id == self._bae_run_id:
                self._bae_thread = t
                t.start()
        return len(todo)

    def stop_bae(self):
        with self._bae_lock:
            self._bae_stop.set()

    def stop_sr(self):
        with self._sr_lock:
            self._sr_stop.set()
            self._sr_run_id += 1

    def get_mod_sr(self, diff_ids, mods=None):
        sr_key, _ = sr_mods_key(mods)
        if sr_key == "NM" or not diff_ids:
            return {}
        bids = [int(x) for x in diff_ids if x]
        found = self._analysis_store.get_mod_stars(bids, sr_key)
        return {str(k): v for k, v in found.items()}

    def calc_visible_sr(self, items, mods=None):
        self._touch_ui_activity()
        sr_key, mod_bits = sr_mods_key(mods)
        if sr_key == "NM" or not items:
            self.stop_sr()
            return {"sr_key": sr_key, "values": {}, "pending": 0}

        ordered_items: list[tuple[int, int, str]] = []
        seen_bids: set[int] = set()
        for it in items:
            try:
                sid = int(it.get("sid") or it.get("id") or 0)
            except (TypeError, ValueError):
                sid = 0
            for d in it.get("diffs") or []:
                bid_raw = d.get("id")
                if not bid_raw:
                    continue
                bid = int(bid_raw)
                if bid in seen_bids:
                    continue
                seen_bids.add(bid)
                ordered_items.append((sid, bid, str(d.get("v") or "")))

        if not ordered_items:
            return {"sr_key": sr_key, "values": {}, "pending": 0}

        all_bids = [bid for _, bid, _ in ordered_items]
        cached_map = self._analysis_store.get_all_mod_stars(sr_key)
        values: dict[int, float] = {bid: cached_map[bid] for bid in all_bids if bid in cached_map}

        have = set(self._have) | set(self._local_lib.sets)
        cache_dir = data_dir() / "osu_cache"
        local_todo: list[tuple[int, int, str]] = []
        remote_todo: list[tuple[int, int, str]] = []
        for sid, bid, ver in ordered_items:
            if bid in values:
                continue
            has_local = (
                (sid in have)
                or (self._pp._cache_osu_get(bid) is not None)
                or (cache_dir / f"{bid}.osu").is_file()
            )
            if has_local:
                local_todo.append((sid, bid, ver))
            else:
                remote_todo.append((sid, bid, ver))

        if local_todo:
            need_songs = any(sid in have for sid, _, _ in local_todo)
            set_dirs_by_id = self._get_songs_dir_index() if need_songs else {}

            def _calc_local(entry: tuple[int, int, str]) -> tuple[int, int, str, float | None]:
                sid, bid, ver = entry
                raw = self._pp.get_osu_bytes(sid, bid, ver, None, fetch_remote=False)
                if raw is None and sid in set_dirs_by_id:
                    raw = self._pp.find_in_set_dirs(set_dirs_by_id[sid], bid, ver)
                    if raw is not None:
                        self._pp._cache_osu_put(bid, raw)
                if raw is None:
                    return sid, bid, ver, None
                sr_val = calc_sr_from_bytes(raw, mod_bits)
                return sid, bid, ver, sr_val

            new_entries: list[tuple[int, str, float]] = []
            max_local = min(2 if (os.cpu_count() or 2) <= 4 else 4, len(local_todo))
            with ThreadPoolExecutor(max_workers=max_local) as pool:
                for sid, bid, ver, sr_val in pool.map(_calc_local, local_todo):
                    if sr_val is not None:
                        values[bid] = sr_val
                        new_entries.append((bid, sr_key, sr_val))
                    else:
                        remote_todo.append((sid, bid, ver))
            if new_entries:
                self._analysis_store.put_mod_stars(new_entries)

        with self._sr_lock:
            self._sr_stop.set()
            self._sr_run_id += 1
            run_id = self._sr_run_id
            if not remote_todo:
                self._sr_thread = None
                return {"sr_key": sr_key, "values": {str(k): v for k, v in values.items()}, "pending": 0}
            self._sr_stop = threading.Event()
            stop = self._sr_stop

        def sr_coordinator():
            work_q: queue.Queue[tuple[int, int, str]] = queue.Queue()
            for item in remote_todo:
                work_q.put(item)
            batch_lock = threading.Lock()
            pending_sr: list[tuple[int, str, float]] = []

            def _flush(entries: list[tuple[int, str, float]]):
                if not entries:
                    return
                try:
                    self._analysis_store.put_mod_stars(entries)
                except OSError:
                    return
                with self._sr_lock:
                    if run_id == self._sr_run_id:
                        self._sr_version += 1

            def worker():
                while not stop.is_set():
                    try:
                        sid, bid, ver = work_q.get_nowait()
                    except queue.Empty:
                        return
                    raw = self._pp.get_osu_bytes(
                        sid, bid, ver, None, fetch_remote=True, save_disk=False, stop=stop, balanced=True
                    )
                    if raw is None or stop.is_set():
                        continue
                    sr_val = calc_sr_from_bytes(raw, mod_bits)
                    if sr_val is None or stop.is_set():
                        continue
                    flush_batch: list[tuple[int, str, float]] | None = None
                    with batch_lock:
                        pending_sr.append((bid, sr_key, sr_val))
                        if len(pending_sr) >= 4:
                            flush_batch = list(pending_sr)
                            pending_sr.clear()
                    if flush_batch:
                        _flush(flush_batch)

            n_workers = min(4 if (os.cpu_count() or 4) <= 4 else 6, len(remote_todo))
            workers = [threading.Thread(target=worker, daemon=True) for _ in range(n_workers)]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
            with batch_lock:
                rem = list(pending_sr)
                pending_sr.clear()
            if rem and not stop.is_set():
                _flush(rem)

        t = threading.Thread(target=sr_coordinator, daemon=True)
        with self._sr_lock:
            if run_id == self._sr_run_id:
                self._sr_thread = t
                t.start()
        return {"sr_key": sr_key, "values": {str(k): v for k, v in values.items()}, "pending": len(remote_todo)}

    def analyze_styles(self, filters, sort="plays"):
        self.stop_styles()
        raw_f = dict(filters or {})
        is_local = str(raw_f.get("view") or "").lower() == "local"
        eff_raw = dict(raw_f, view="all", played_only=False, min_plays=0) if is_local else raw_f
        target_lib = self._local_lib if is_local else self._lib
        self._style_lib = target_lib
        todo = target_lib.collect_style_todo(eff_raw, sort)
        if not todo:
            target_lib.style_total = 0
            target_lib.style_done = 0
            return 0
        self._style_stop = threading.Event()
        self._style_thread = threading.Thread(
            target=target_lib.analyze_styles_items,
            args=(
                todo,
                self._pp,
                self._songs_dir(),
                self._style_stop,
                lambda sid, bid, raw: get_or_extract(self._analysis_store, raw, difficulty_id=bid, set_id=sid, mods="NM"),
            ),
            daemon=True,
        )
        self._style_thread.start()
        return len(todo)

    def stop_styles(self):
        self._style_stop.set()

    def refine_sizes(self, filters):
        self.stop_sizes()
        bae_lookup, _ = self._bae_lookup_for_filters(filters)
        mod_sr_map = self._mod_sr_map_for_filters(filters)
        items, _, f = self._lib.select(
            filters, self._have, self._blocked() - self._have, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map
        )
        ids = [i["id"] for i in items]
        self._size_stop = threading.Event()
        self._size_thread = threading.Thread(target=self._lib.refine_sizes, args=(ids, f["video"], self._size_stop), daemon=True)
        self._size_thread.start()
        return len(ids)

    def stop_sizes(self):
        self._size_stop.set()

    # ---------------------------------------------------------- download & collections
    def collection_info(self, filters=None):
        self.rescan_songs()
        d = self._songs_dir()
        db_path = collection_db_path(d)
        existing_names: list[str] = []
        db_exists = False
        if db_path and db_path.is_file():
            db_exists = True
            try:
                _, cols = read_collection_db(db_path)
                existing_names = [name for name, _ in cols]
            except Exception:
                existing_names = []
        raw_f = dict(filters or {})
        is_local = str(raw_f.get("view") or "").lower() == "local"
        eff_raw = dict(raw_f, view="all", played_only=False, min_plays=0) if is_local else raw_f
        target_lib = self._local_lib if is_local else self._lib
        bae_lookup, _ = self._bae_lookup_for_filters(eff_raw)
        mod_sr_map = self._mod_sr_map_for_filters(eff_raw)
        specs_all = target_lib.collection_specs(eff_raw, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map)
        have_matched = len(specs_all) if is_local else sum(1 for sid in specs_all if sid in self._have)
        last_dl = len(self._last_dl_ids & self._have)
        default_name = (self._lib.source.get("name") or APP_AUTHOR).strip() or APP_AUTHOR
        return {
            "default_name": default_name,
            "osu_running": is_osu_running(),
            "db_path": str(db_path) if db_path else "",
            "db_exists": db_exists,
            "existing_names": existing_names,
            "have_matched_sets": have_matched,
            "last_dl_sets": last_dl,
        }

    def create_collection(self, name, filters=None, scope="have_filtered", only_matching=True, replace=False):
        self.rescan_songs()
        d = self._songs_dir()
        f = dict(filters or {})
        if scope == "last_download":
            target_ids = self._last_dl_ids & self._have
            specs = self._lib.collection_specs(f, set_ids=target_ids)
        elif str(f.get("view") or "").lower() == "local":
            eff_f = dict(f, view="all", played_only=False, min_plays=0)
            bae_lookup, _ = self._bae_lookup_for_filters(eff_f)
            mod_sr_map = self._mod_sr_map_for_filters(eff_f)
            with self._lib.lock:
                pack_ids = set(self._lib.sets)
            only_ids = pack_ids if f.get("only_in_pack") else None
            specs = self._local_lib.collection_specs(
                eff_f, set_ids=only_ids, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map
            )
        else:
            bae_lookup, _ = self._bae_lookup_for_filters(f)
            mod_sr_map = self._mod_sr_map_for_filters(f)
            all_specs = self._lib.collection_specs(f, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map)
            specs = {sid: sp for sid, sp in all_specs.items() if sid in self._have}
        return update_osu_collection(d, name, specs, only_matching=bool(only_matching), replace=bool(replace))

    def start_download(self, filters):
        if self._dl.is_running():
            return self.enqueue_download(filters)
        d = self._songs_dir()
        if not d:
            return {"ok": False, "error": "no_folder"}
        self.stop_sizes()
        self.stop_styles()
        self.stop_bae()
        self.stop_sr()
        self.rescan_songs()
        filters_copy = dict(filters or {})
        bae_lookup, _ = self._bae_lookup_for_filters(filters_copy)
        mod_sr_map = self._mod_sr_map_for_filters(filters_copy)
        items, total, f = self._lib.select(
            filters_copy, self._have, self._blocked() - self._have, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map
        )
        if not items:
            return {"ok": False, "error": "nothing"}

        self._last_dl_ids = set()
        self._auto_col_result = None

        def on_ok(sid: int):
            self._have.add(sid)
            self._last_dl_ids.add(sid)
            with self._lib.lock:
                self._lib.version += 1
                src_s = self._lib.sets.get(sid)
                src_copy = None
                if src_s is not None:
                    src_copy = {
                        "id": int(src_s["id"]),
                        "artist": src_s.get("artist", ""),
                        "title": src_s.get("title", ""),
                        "creator": src_s.get("creator", ""),
                        "status": src_s.get("status", "graveyard"),
                        "video": bool(src_s.get("video", False)),
                        "plays": 0,
                        "last_played": int(time.time()),
                        "diffs": [dict(d, p=0) for d in (src_s.get("diffs") or [])],
                        "full": True,
                    }
            if src_copy is not None:
                with self._local_lib.lock:
                    if sid not in self._local_lib.sets:
                        self._local_lib.sets[sid] = src_copy
                        self._local_lib._rebuild_bid_index()
                    self._local_lib.version += 1

        def on_done(dl_ids: list[int], _cancelled: bool):
            if not (self._settings.get("auto_collection") and dl_ids):
                return
            self.rescan_songs()
            col_bae_lookup, _ = self._bae_lookup_for_filters(filters_copy)
            col_mod_sr_map = self._mod_sr_map_for_filters(filters_copy)
            specs = self._lib.collection_specs(filters_copy, bae_lookup=col_bae_lookup, mod_sr_map=col_mod_sr_map)
            target_specs = {sid: sp for sid, sp in specs.items() if sid in self._have}
            if not target_specs:
                target_specs = self._lib.collection_specs(
                    filters_copy, set_ids=set(dl_ids) & self._have, bae_lookup=col_bae_lookup, mod_sr_map=col_mod_sr_map
                )
            col_name = (self._lib.source.get("name") or APP_AUTHOR).strip() or APP_AUTHOR
            self._auto_col_result = update_osu_collection(
                d, col_name, target_specs, only_matching=True, replace=False
            )

        ok = self._dl.start(
            items,
            d,
            f["video"],
            total,
            on_ok=on_ok,
            on_done=on_done,
            use_osu_direct=bool(self._settings.get("use_osu_direct", False)),
        )
        return {"ok": ok, "count": len(items)}

    def enqueue_download(self, filters):
        if not self._dl.is_running():
            return self.start_download(filters)
        self.rescan_songs()
        filters_copy = dict(filters or {})
        bae_lookup, _ = self._bae_lookup_for_filters(filters_copy)
        mod_sr_map = self._mod_sr_map_for_filters(filters_copy)
        items, total, _ = self._lib.select(
            filters_copy,
            self._have | self._dl.queued_ids(),
            self._blocked() - self._have,
            bae_lookup=bae_lookup,
            mod_sr_map=mod_sr_map,
        )
        if not items:
            return {"ok": False, "error": "already_queued"}
        added = self._dl.enqueue(items, total)
        if added <= 0:
            return {"ok": False, "error": "already_queued"}
        return {"ok": True, "added": added, "queued": True}

    def pause(self):
        self._dl.pause()

    def resume(self):
        self._dl.resume()

    def cancel(self):
        self._dl.cancel()

    def clear_download(self):
        self._dl.clear_finished()


def _load_embedded_web() -> str | None:
    try:
        from core._embedded_web import get_html
        return get_html()
    except ImportError:
        return None


def main():
    api = Api()
    embedded_html = _load_embedded_web()
    if embedded_html is not None:
        window = webview.create_window(APP_TITLE, html=embedded_html, js_api=api, width=1280, height=820,
                                       min_size=(980, 640), background_color="#16131c")
    else:
        web = resource_dir() / "web" / "index.html"
        window = webview.create_window(APP_TITLE, str(web), js_api=api, width=1280, height=820,
                                       min_size=(980, 640), background_color="#16131c")
    api._window = window

    def on_closing():
        api._load_stop.set()
        api._local_bae_stop.set()
        api.stop_sizes()
        api.stop_styles()
        api.stop_bae()
        api.stop_sr()
        api._dl.cancel()
        api._updater.cancel()
        api._lib.stop_background()
        if api._style_thread and api._style_thread.is_alive():
            api._style_thread.join(timeout=3)
        if api._bae_thread and api._bae_thread.is_alive():
            api._bae_thread.join(timeout=3)
        if api._sr_thread and api._sr_thread.is_alive():
            api._sr_thread.join(timeout=2)
        if api._local_bae_thread and api._local_bae_thread.is_alive():
            api._local_bae_thread.join(timeout=3)
        api._cache.save()
        api._lib.style_cache.save()
        api._analysis_store.close()

    window.events.closing += on_closing
    debug = (not is_compiled()) and ("--debug" in sys.argv)
    webview.start(debug=debug, private_mode=False, storage_path=str(data_dir() / "webview"))


if __name__ == "__main__":
    main()
