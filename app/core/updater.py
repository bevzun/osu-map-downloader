"""Check GitHub Releases for newer versions and optionally apply Windows updates in-place."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

from .net import session
from .paths import APP_VERSION, data_dir, is_compiled

RELEASES_API_URL = "https://api.github.com/repos/bevzun/osu-map-downloader/releases/latest"
ALLOWED_DOWNLOAD_PREFIX = "https://github.com/bevzun/osu-map-downloader/releases/download/"

_VER_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)")
_SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
_SHORT_UK_RE = re.compile(r"<!--\s*short-uk\s*-->(.*?)<!--\s*/short-uk\s*-->", re.S | re.I)
_SHORT_EN_RE = re.compile(r"<!--\s*short-en\s*-->(.*?)<!--\s*/short-en\s*-->", re.S | re.I)
_SHORT_RU_RE = re.compile(r"<!--\s*short-ru\s*-->(.*?)<!--\s*/short-ru\s*-->", re.S | re.I)


def parse_version(tag: str) -> tuple[int, ...]:
    m = _VER_RE.match(str(tag or "").strip())
    if not m:
        return (0,)
    return tuple(int(p) for p in m.group(1).split("."))


def is_newer(remote_tag: str, current_ver: str = APP_VERSION) -> bool:
    rv = list(parse_version(remote_tag))
    cv = list(parse_version(current_ver))
    n = max(len(rv), len(cv))
    rv.extend([0] * (n - len(rv)))
    cv.extend([0] * (n - len(cv)))
    return tuple(rv) > tuple(cv)


def current_exe_path() -> Path | None:
    """Return the user-facing .exe path when running as a compiled Windows build."""
    if sys.platform != "win32" or not is_compiled():
        return None
    candidates = []
    onefile_bin = os.environ.get("NUITKA_ONEFILE_BINARY", "").strip()
    if onefile_bin:
        candidates.append(onefile_bin)
    if sys.argv and sys.argv[0]:
        candidates.append(sys.argv[0])
    if sys.executable:
        candidates.append(sys.executable)
    for raw in candidates:
        try:
            p = Path(raw).resolve()
        except OSError:
            continue
        if p.suffix.lower() == ".exe" and p.is_file() and "onefile_" not in str(p).lower():
            return p
    return None


def can_self_update() -> bool:
    return current_exe_path() is not None


def _clean_short_item(line: str, limit: int = 78) -> str:
    s = re.sub(r"^[-*•]\s*", "", line.strip())
    s = s.replace("**", "").replace("`", "").rstrip(":").strip()
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def _bullets_from_block(block: str, max_items: int) -> list[str]:
    items: list[str] = []
    for raw in block.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("---"):
            continue
        # Only take top-level bullets when indent check matters, or non-empty lines inside explicit comment blocks
        low = stripped.lower()
        if "sha-256" in low or "virustotal" in low:
            continue
        item = _clean_short_item(stripped)
        if len(item) >= 4:
            items.append(item)
        if len(items) >= max_items:
            break
    return items


def extract_changes(body: str, max_items: int = 4) -> dict[str, list[str]]:
    """Extract concise per-language changelog bullets from a GitHub Release body."""
    raw_body = str(body or "")
    uk_items: list[str] = []
    en_items: list[str] = []
    ru_items: list[str] = []

    m_uk = _SHORT_UK_RE.search(raw_body)
    m_en = _SHORT_EN_RE.search(raw_body)
    m_ru = _SHORT_RU_RE.search(raw_body)
    if m_uk:
        uk_items = _bullets_from_block(m_uk.group(1), max_items)
    if m_en:
        en_items = _bullets_from_block(m_en.group(1), max_items)
    if m_ru:
        ru_items = _bullets_from_block(m_ru.group(1), max_items)

    if not uk_items or not en_items or not ru_items:
        stripped_body = re.sub(r"<!--.*?-->", "", raw_body, flags=re.S)
        buckets: dict[str, list[str]] = {"uk": [], "en": [], "ru": []}
        active = "uk"
        for ln in stripped_body.splitlines():
            hm = re.match(r"^#{1,4}\s+(.+?)\s*$", ln.strip())
            if hm:
                ht = hm.group(1).lower()
                if re.search(r"english|what'?s new|\ben\b", ht):
                    active = "en"
                elif re.search(r"что нового|русск|\bru\b", ht):
                    active = "ru"
                elif re.search(r"що нового|українськ|\buk\b|\bua\b", ht):
                    active = "uk"
                continue
            if not re.match(r"^[-*]\s+", ln):
                continue
            low = ln.lower()
            if "sha-256" in low or "virustotal" in low or ".zip" in low or ".exe`" in low:
                continue
            c = _clean_short_item(ln)
            if len(c) >= 6 and len(buckets[active]) < max_items:
                buckets[active].append(c)

        if not uk_items:
            uk_items = buckets["uk"]
        if not en_items:
            en_items = buckets["en"]
        if not ru_items:
            ru_items = buckets["ru"]

    return {"uk": uk_items, "en": en_items, "ru": ru_items}


def extract_summary(body: str) -> str:
    """Pick 1-2 short bullet lines from GitHub Release markdown for the floating toast."""
    lines: list[str] = []
    for raw in str(body or "").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith("---") or s.startswith(">") or s.startswith("<!--"):
            continue
        lower = s.lower()
        if "sha-256" in lower or "virustotal" in lower or "english summary" in lower:
            continue
        s = re.sub(r"^[-*•]\s*", "", s)
        s = s.replace("**", "").replace("`", "")
        if len(s) < 6:
            continue
        lines.append(s)
        if len(lines) >= 2:
            break
    out = " · ".join(lines)
    if len(out) > 180:
        out = out[:177].rstrip() + "…"
    return out


def _extract_sha256(asset: dict, body: str) -> str:
    digest = str(asset.get("digest") or "").strip()
    if digest.lower().startswith("sha256:"):
        h = digest.split(":", 1)[1].strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", h):
            return h
    m = _SHA256_RE.search(str(body or ""))
    return m.group(1).lower() if m else ""


def check_latest_release(current_version: str = APP_VERSION, timeout: float = 10.0) -> dict:
    """Fetch latest GitHub Release metadata safely (never raises)."""
    try:
        r = session().get(
            RELEASES_API_URL,
            headers={"Accept": "application/vnd.github+json"},
            timeout=timeout,
        )
        if r.status_code != 200:
            return {"ok": False, "available": False, "error": f"http_{r.status_code}"}
        js = r.json()
    except Exception:
        return {"ok": False, "available": False, "error": "network"}

    tag = str(js.get("tag_name") or "").strip()
    if not tag:
        return {"ok": False, "available": False, "error": "invalid"}

    clean_ver = tag.lstrip("vV")
    html_url = str(js.get("html_url") or "")
    body = str(js.get("body") or "")

    assets = js.get("assets") or []
    picked = None
    for ext in (".zip", ".exe"):
        for a in assets:
            name = str(a.get("name") or "")
            url = str(a.get("browser_download_url") or "")
            if name.lower().endswith(ext) and url.startswith(ALLOWED_DOWNLOAD_PREFIX):
                picked = a
                break
        if picked is not None:
            break

    asset_name = str(picked.get("name") or "") if picked else ""
    asset_url = str(picked.get("browser_download_url") or "") if picked else ""
    asset_size = int(picked.get("size") or 0) if picked else 0
    sha256 = _extract_sha256(picked, body) if picked else ""

    return {
        "ok": True,
        "available": is_newer(tag, current_version),
        "current": current_version,
        "version": clean_ver,
        "tag": tag,
        "url": html_url,
        "summary": extract_summary(body),
        "changes": extract_changes(body),
        "asset_name": asset_name,
        "asset_url": asset_url,
        "asset_size": asset_size,
        "sha256": sha256,
        "can_install": can_self_update() and bool(asset_url),
    }


def _clean_child_env() -> dict[str, str]:
    """Strip Nuitka onefile env vars so a relaunched updated .exe starts cleanly."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("NUITKA_")}


def _vbs_lit(val: Path | str) -> str:
    return str(val).replace('"', '""')


def build_apply_vbs_script(
    staged_exe: Path,
    target_exe: Path,
    staged_readme: Path | None = None,
    log_path: Path | None = None,
) -> str:
    """Build a pure-GUI Windows Script Host (.vbs) updater (zero console windows)."""
    lines = [
        'Set fso = CreateObject("Scripting.FileSystemObject")',
        'Set sh = CreateObject("WScript.Shell")',
        "moved = False",
        'lastErr = ""',
        "For i = 1 To 60",
        "  On Error Resume Next",
        "  Err.Clear",
        f'  fso.CopyFile "{_vbs_lit(staged_exe)}", "{_vbs_lit(target_exe)}", True',
        "  If Err.Number = 0 Then",
        "    moved = True",
        "    On Error GoTo 0",
        "    Exit For",
        "  End If",
        '  lastErr = Err.Number & ": " & Err.Description',
        "  On Error GoTo 0",
        "  WScript.Sleep 500",
        "Next",
    ]
    if log_path is not None:
        lines.extend([
            "On Error Resume Next",
            f'Set lf = fso.CreateTextFile("{_vbs_lit(log_path)}", True, True)',
            'lf.WriteLine "moved=" & CStr(moved) & " tries=" & CStr(i) & " err=" & lastErr',
            "lf.Close",
            "On Error GoTo 0",
        ])
    lines.extend([
        "If moved Then",
        "  On Error Resume Next",
    ])
    if staged_readme is not None:
        target_readme = target_exe.with_name("README.txt")
        lines.extend([
            f'  If fso.FileExists("{_vbs_lit(target_readme)}") Then',
            f'    fso.CopyFile "{_vbs_lit(staged_readme)}", "{_vbs_lit(target_readme)}", True',
            "  End If",
        ])
    lines.extend([
        f'  sh.CurrentDirectory = "{_vbs_lit(target_exe.parent)}"',
        f'  sh.Run Chr(34) & "{_vbs_lit(target_exe)}" & Chr(34), 1, False',
        "  On Error GoTo 0",
        "End If",
        "On Error Resume Next",
        f'If fso.FolderExists("{_vbs_lit(staged_exe.parent)}") Then',
        f'  fso.DeleteFolder "{_vbs_lit(staged_exe.parent)}", True',
        "End If",
        "fso.DeleteFile WScript.ScriptFullName, True",
        "On Error GoTo 0",
    ])
    return "\r\n".join(lines) + "\r\n"


def _find_wscript_exe() -> str | None:
    if sys.platform != "win32":
        return None
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    cand = Path(sys_root) / "System32" / "wscript.exe"
    if cand.is_file():
        return str(cand)
    return shutil.which("wscript.exe")


def build_apply_script(
    staged_exe: Path,
    target_exe: Path,
    pids: list[int],
    staged_readme: Path | None = None,
) -> str:
    """Build a detached Windows batch script to swap the running .exe and relaunch it."""
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        "setlocal",
        'set "MOVED=0"',
        "for /L %%i in (1,1,30) do (",
        f'  move /Y "{staged_exe}" "{target_exe}" >nul 2>&1 && (set "MOVED=1" & goto :moved_ok)',
        '  powershell -NoProfile -NonInteractive -WindowStyle Hidden -Command "Start-Sleep -Milliseconds 500" >nul 2>&1',
        ")",
        ":moved_ok",
        'if "%MOVED%"=="1" (',
    ]
    if staged_readme is not None:
        target_readme = target_exe.with_name("README.txt")
        lines.append(f'  if exist "{target_readme}" move /Y "{staged_readme}" "{target_readme}" >nul 2>&1')
    lines.extend([
        f'  start "" /D "{target_exe.parent}" "{target_exe}"',
        ")",
        f'rmdir /S /Q "{staged_exe.parent}" >nul 2>&1',
        '(goto) 2>nul & del /F /Q "%~f0" >nul 2>&1',
    ])
    return "\r\n".join(lines) + "\r\n"


class Updater:
    """Manages update checks, dismiss/skip state, verified downloads, and install handoff."""

    def __init__(self):
        self._lock = threading.Lock()
        self._state = "idle"  # idle | checking | downloading | verifying | applying | error
        self._info: dict | None = None
        self._got = 0
        self._total = 0
        self._error = ""
        self._dismissed_session = False
        self._manual_checked = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def check_async(self, manual: bool = False):
        def run():
            self.check_sync(manual=manual)

        threading.Thread(target=run, daemon=True).start()

    def check_sync(self, manual: bool = False) -> dict:
        with self._lock:
            if self._state in ("downloading", "verifying", "applying"):
                return self.status()
            self._state = "checking"
            self._error = ""
            if manual:
                self._manual_checked = True
                self._dismissed_session = False
        info = check_latest_release()
        with self._lock:
            self._info = info
            if info.get("ok"):
                self._state = "idle"
            else:
                self._state = "error" if manual else "idle"
                self._error = str(info.get("error") or "network")
        return info

    def dismiss(self):
        with self._lock:
            self._dismissed_session = True

    def cancel(self):
        self._stop.set()

    def status(self, skipped_version: str = "") -> dict:
        with self._lock:
            info = dict(self._info) if self._info else None
            avail = bool(info and info.get("available"))
            ver = str(info.get("version") or "") if info else ""
            skipped = bool(skipped_version) and ver == str(skipped_version)
            banner_visible = avail and not self._dismissed_session and (self._manual_checked or not skipped)
            return {
                "state": self._state,
                "got": self._got,
                "total": self._total,
                "error": self._error,
                "banner_visible": banner_visible,
                "available": avail,
                "version": ver,
                "tag": str(info.get("tag") or "") if info else "",
                "url": str(info.get("url") or "") if info else "",
                "summary": str(info.get("summary") or "") if info else "",
                "changes": info.get("changes") if (info and isinstance(info.get("changes"), dict)) else {"uk": [], "en": [], "ru": []},
                "asset_name": str(info.get("asset_name") or "") if info else "",
                "asset_size": int(info.get("asset_size") or 0) if info else 0,
                "can_install": bool(info and info.get("can_install")),
            }

    def start_install(self, on_ready_to_exit=None, target_exe: Path | None = None) -> dict:
        with self._lock:
            if self._state in ("downloading", "verifying", "applying"):
                return {"ok": False, "error": "busy"}
            info = dict(self._info) if self._info else None
            if not info or not info.get("available"):
                return {"ok": False, "error": "no_update"}
            url = str(info.get("asset_url") or "")
            if not url.startswith(ALLOWED_DOWNLOAD_PREFIX):
                return {"ok": False, "error": "untrusted_url"}
            target = target_exe if target_exe is not None else current_exe_path()
            if target is None or not target.is_file():
                return {"ok": False, "error": "dev"}

            self._stop.clear()
            self._state = "downloading"
            self._got = 0
            self._total = int(info.get("asset_size") or 0)
            self._error = ""
            self._thread = threading.Thread(
                target=self._download_and_apply,
                args=(info, target, on_ready_to_exit),
                daemon=True,
            )
            self._thread.start()
            return {"ok": True}

    def _fail(self, code: str):
        with self._lock:
            self._state = "error"
            self._error = code

    def _download_and_apply(self, info: dict, target: Path, on_ready_to_exit):
        updates_dir = data_dir() / "updates"
        updates_dir.mkdir(parents=True, exist_ok=True)
        asset_name = Path(str(info.get("asset_name") or "update.zip")).name
        dl_path = updates_dir / f"{asset_name}.part"
        staged_dir = updates_dir / "staged"
        shutil.rmtree(staged_dir, ignore_errors=True)
        staged_dir.mkdir(parents=True, exist_ok=True)

        try:
            url = str(info["asset_url"])
            hasher = hashlib.sha256()
            got = 0
            with session().get(url, stream=True, timeout=(15, 60), allow_redirects=True) as r:
                if r.status_code != 200:
                    self._fail(f"http_{r.status_code}")
                    return
                total = int(r.headers.get("Content-Length") or info.get("asset_size") or 0)
                with self._lock:
                    self._total = total
                with open(dl_path, "wb") as f:
                    for chunk in r.iter_content(64 * 1024):
                        if self._stop.is_set():
                            dl_path.unlink(missing_ok=True)
                            with self._lock:
                                self._state = "idle"
                            return
                        if not chunk:
                            continue
                        f.write(chunk)
                        hasher.update(chunk)
                        got += len(chunk)
                        with self._lock:
                            self._got = got

            with self._lock:
                self._state = "verifying"

            expected_sha = str(info.get("sha256") or "").lower()
            if expected_sha and hasher.hexdigest().lower() != expected_sha:
                dl_path.unlink(missing_ok=True)
                self._fail("hash_mismatch")
                return

            staged_exe = staged_dir / "OsuMapDownloader.exe"
            staged_readme: Path | None = None
            if asset_name.lower().endswith(".zip"):
                with zipfile.ZipFile(dl_path, "r") as zf:
                    for zi in zf.infolist():
                        if zi.is_dir():
                            continue
                        bname = Path(zi.filename).name
                        if bname.lower() == "osumapdownloader.exe":
                            staged_exe.write_bytes(zf.read(zi.filename))
                        elif bname.lower() == "readme.txt":
                            staged_readme = staged_dir / "README.txt"
                            staged_readme.write_bytes(zf.read(zi.filename))
                dl_path.unlink(missing_ok=True)
            else:
                shutil.move(str(dl_path), str(staged_exe))

            if not staged_exe.is_file() or staged_exe.stat().st_size < 1_000_000:
                self._fail("bad_package")
                return
            with open(staged_exe, "rb") as ef:
                if ef.read(2) != b"MZ":
                    self._fail("bad_package")
                    return

            child_env = _clean_child_env()
            wscript_exe = _find_wscript_exe()
            if wscript_exe:
                vbs_path = updates_dir / "apply_update.vbs"
                log_path = updates_dir / "last_update.log"
                vbs_path.write_text(
                    build_apply_vbs_script(
                        staged_exe,
                        target,
                        staged_readme=staged_readme,
                        log_path=log_path,
                    ),
                    encoding="utf-16",
                )
                popen_kwargs: dict = {
                    "env": child_env,
                    "cwd": str(updates_dir),
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "close_fds": True,
                }
                if sys.platform == "win32":
                    popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                subprocess.Popen([wscript_exe, "//B", "//Nologo", str(vbs_path)], **popen_kwargs)
            else:
                pids = [os.getpid()]
                parent_env = os.environ.get("NUITKA_ONEFILE_PARENT", "").strip()
                if parent_env.isdigit() and int(parent_env) not in pids:
                    pids.append(int(parent_env))

                cmd_path = updates_dir / "apply_update.cmd"
                cmd_path.write_text(
                    build_apply_script(staged_exe, target, pids, staged_readme=staged_readme),
                    encoding="utf-8",
                )

                popen_kwargs = {
                    "env": child_env,
                    "cwd": str(updates_dir),
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "close_fds": True,
                }
                if sys.platform == "win32":
                    si = subprocess.STARTUPINFO()
                    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    si.wShowWindow = 0
                    popen_kwargs["startupinfo"] = si
                    popen_kwargs["creationflags"] = (
                        getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    )
                subprocess.Popen(["cmd.exe", "/c", str(cmd_path)], **popen_kwargs)

            with self._lock:
                self._state = "applying"
            if on_ready_to_exit is not None:
                on_ready_to_exit()
        except Exception:
            dl_path.unlink(missing_ok=True)
            self._fail("generic")
