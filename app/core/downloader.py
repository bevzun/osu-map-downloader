"""Background downloader: tries several mirrors, respects rate limits, supports pause/resume/cancel."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import webbrowser
from collections import deque
from pathlib import Path

import requests

from .collections import is_osu_running
from .net import MIRRORS, filename_from_headers, limiter_for, retry_after, session
from .paths import data_dir, has_osu_protocol

MAX_FAILS = 3  # after this many failed runs a set is skipped (can be reset in the UI)
_OSU_URI_RE = re.compile(r"^osu://(?:dl|b|s)/\d+$")


def open_osu_uri(uri: str) -> bool:
    """Open a validated osu://dl/<id>, osu://b/<id>, or osu://s/<id> link via the registered OS handler."""
    u = str(uri or "").strip()
    if not _OSU_URI_RE.fullmatch(u):
        return False
    try:
        if sys.platform == "win32":
            os.startfile(u)
        else:
            webbrowser.open(u)
        return True
    except OSError:
        return False


def is_set_present_in_songs(folder: Path, sid: int) -> bool:
    """Return True when beatmapset `sid` exists in Songs/ as an imported folder or .osz archive."""
    if sid <= 0 or not folder.is_dir():
        return False
    sid_str = str(sid)
    prefix = f"{sid_str} "
    osz_re = re.compile(rf"^n?{sid}(?:\D|$)")
    try:
        with os.scandir(folder) as it:
            for e in it:
                name = e.name
                low = name.lower()
                if e.is_file() and low.endswith(".osz") and not low.endswith(".osz.part") and osz_re.match(name):
                    try:
                        if e.stat().st_size > 100:
                            return True
                    except OSError:
                        continue
                elif e.is_dir() and (name == sid_str or name.startswith(prefix)):
                    try:
                        with os.scandir(e.path) as sub:
                            if any(se.is_file() and se.name.lower().endswith(".osu") for se in sub):
                                return True
                    except OSError:
                        continue
    except OSError:
        return False
    return False


class DownloadState:
    """Remembers sets that are missing on every mirror or keep failing, across app restarts."""

    def __init__(self):
        self.path = data_dir() / "download_state.json"
        self._lock = threading.Lock()
        self.unavailable: set[int] = set()
        self.fails: dict[int, int] = {}
        try:
            js = json.loads(self.path.read_text("utf-8"))
            self.unavailable = set(js.get("unavailable", []))
            self.fails = {int(k): v for k, v in js.get("fails", {}).items()}
        except Exception:
            pass

    def save(self):
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"unavailable": sorted(self.unavailable),
                                       "fails": {str(k): v for k, v in self.fails.items()}}), "utf-8")
            tmp.replace(self.path)

    def skipped(self) -> set[int]:
        return self.unavailable | {k for k, v in self.fails.items() if v >= MAX_FAILS}

    def reset(self):
        self.unavailable.clear()
        self.fails.clear()
        self.save()


class Downloader:
    def __init__(self, state: DownloadState):
        self.state = state
        self.thread: threading.Thread | None = None
        self.stop = threading.Event()
        self.unpaused = threading.Event()
        self.unpaused.set()
        self.lock = threading.Lock()
        self.on_ok = None
        self.on_done = None
        self._items: list[dict] = []
        self._queued_ids: set[int] = set()
        self._osu_direct_timeout = 25.0
        self._osu_direct_pace = 1.2
        self._active_resp: requests.Response | None = None
        self._reset_progress()

    def _reset_progress(self):
        self.p = {
            "running": False, "paused": False, "finished": False, "cancelled": False,
            "total": 0, "index": 0, "ok": 0, "failed": 0, "missing": 0, "skipped": 0,
            "bytes_total": 0, "bytes_done": 0,
            "current": None,  # {id, title, mirror, got, size}
            "wait_until": 0, "wait_reason": "",
            "speed": 0.0, "log": deque(maxlen=200), "started": 0,
        }
        self._speed_samples: deque = deque(maxlen=50)

    # ---------- public API
    def start(
        self,
        items: list[dict],
        folder: str,
        video: bool,
        est_bytes: int,
        on_ok=None,
        on_done=None,
        use_osu_direct: bool = False,
        osu_direct_timeout: float = 25.0,
        osu_direct_pace: float = 1.2,
    ):
        old_thread: threading.Thread | None = None
        with self.lock:
            if self.thread and self.thread.is_alive():
                if self.stop.is_set():
                    old_thread = self.thread
                else:
                    return False
        if old_thread is not None:
            old_thread.join(timeout=3.0)
        with self.lock:
            if self.thread and self.thread.is_alive():
                return False
            self.on_ok = on_ok
            self.on_done = on_done
            self._reset_progress()
            self._items = [dict(it) for it in items]
            self._queued_ids = {int(it["id"]) for it in self._items if it.get("id") is not None}
            self._osu_direct_timeout = max(0.05, float(osu_direct_timeout))
            self._osu_direct_pace = max(0.0, float(osu_direct_pace))
            self.stop.clear()
            self.unpaused.set()
            self.p.update(running=True, total=len(self._items), bytes_total=est_bytes, started=time.time())
            self.thread = threading.Thread(
                target=self._run,
                args=(Path(folder), video, bool(use_osu_direct)),
                daemon=True,
            )
            self.thread.start()
            return True

    def is_running(self) -> bool:
        with self.lock:
            return bool(self.thread and self.thread.is_alive() and self.p.get("running"))

    def queued_ids(self) -> set[int]:
        with self.lock:
            return set(self._queued_ids)

    def enqueue(self, items: list[dict], est_bytes: int = 0) -> int:
        with self.lock:
            if not (self.thread and self.thread.is_alive()):
                return 0
            new_items: list[dict] = []
            for it in items:
                sid = int(it["id"])
                if sid not in self._queued_ids:
                    self._queued_ids.add(sid)
                    new_items.append(dict(it))
            if not new_items:
                return 0
            self._items.extend(new_items)
            self.p["total"] += len(new_items)
            if est_bytes > 0:
                self.p["bytes_total"] += int(est_bytes)
            return len(new_items)

    def pause(self):
        self.unpaused.clear()
        self.p["paused"] = True

    def resume(self):
        self.unpaused.set()
        self.p["paused"] = False

    def cancel(self):
        self.stop.set()
        self.unpaused.set()
        with self.lock:
            self.p["paused"] = False
            resp = self._active_resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def clear_finished(self):
        with self.lock:
            if not self.p["running"]:
                self.p["finished"] = False

    def progress(self) -> dict:
        with self.lock:
            p = dict(self.p)
            p["log"] = list(self.p["log"])[-60:]
            p["current"] = dict(self.p["current"]) if self.p["current"] else None
        p["wait_left"] = max(0, int(p["wait_until"] - time.time()))
        if p["paused"] or p["wait_left"] > 0:
            p["speed"] = 0.0
        return p

    # ---------- internals
    def _log(self, kind: str, sid: int, title: str, extra: str = ""):
        with self.lock:
            self.p["log"].append({"t": time.strftime("%H:%M:%S"), "k": kind, "id": sid, "title": title, "x": extra})

    def _wait(self, seconds: float, reason: str) -> bool:
        """Interruptible sleep shown in the UI. Returns False if cancelled."""
        self.p["wait_until"], self.p["wait_reason"] = time.time() + seconds, reason
        ok = not self.stop.wait(seconds)
        self.p["wait_until"], self.p["wait_reason"] = 0, ""
        return ok

    def _pause_point(self) -> bool:
        while not self.unpaused.wait(0.5):
            if self.stop.is_set():
                return False
        return not self.stop.is_set()

    def _download_via_osu_direct(self, sid: int, bid: int, title: str, folder: Path) -> str:
        uri = f"osu://dl/{sid}" if sid > 0 else f"osu://b/{bid}"
        with self.lock:
            self.p["current"] = {"id": sid, "title": title, "mirror": f"osu!direct ({uri})", "got": 0, "size": 0}
        if not open_osu_uri(uri):
            return "fallback"
        deadline = time.time() + self._osu_direct_timeout
        while True:
            if not self._pause_point():
                return "cancelled"
            if is_set_present_in_songs(folder, sid):
                self.p["ok"] += 1
                self._log("ok", sid, title, f"osu!direct · {uri}")
                if self._osu_direct_pace > 0 and self.stop.wait(self._osu_direct_pace):
                    return "cancelled"
                return "ok"
            rem = deadline - time.time()
            if rem <= 0:
                return "timeout"
            if self.stop.wait(min(0.5, max(0.05, rem))):
                return "cancelled"

    def _run(self, folder: Path, video: bool, use_osu_direct: bool = False):
        folder.mkdir(parents=True, exist_ok=True)
        cool: dict[str, float] = {}
        ok_ids: list[int] = []
        direct_active = bool(use_osu_direct)
        direct_timeouts = 0
        try:
            idx = 0
            while True:
                if not self._pause_point():
                    break
                with self.lock:
                    if idx >= len(self._items):
                        break
                    it = self._items[idx]
                    idx += 1
                    self.p["index"] = idx
                sid, title = it["id"], it.get("title", "")
                bid = int(it.get("bid") or 0)
                result = None
                if direct_active and has_osu_protocol() and is_osu_running():
                    dres = self._download_via_osu_direct(sid, bid, title, folder)
                    if dres == "cancelled":
                        break
                    if dres == "ok":
                        direct_timeouts = 0
                        result = "ok"
                    else:
                        direct_timeouts += 1
                        if direct_timeouts >= 2:
                            direct_active = False
                            self._log("fail", sid, title, "osu!direct timeout → mirrors")
                if result is None:
                    result = self._download_one(sid, title, folder, video, cool)
                if result == "cancelled":
                    break
                if result == "ok":
                    self.state.fails.pop(sid, None)
                    ok_ids.append(sid)
                    if self.on_ok:
                        self.on_ok(sid)
                elif result == "missing":
                    self.state.unavailable.add(sid)
                    self.p["missing"] += 1
                    self._log("miss", sid, title)
                else:
                    self.state.fails[sid] = self.state.fails.get(sid, 0) + 1
                    self.p["failed"] += 1
                    self._log("fail", sid, title, result)
                self.state.save()
        finally:
            if self.on_done:
                try:
                    self.on_done(ok_ids, self.stop.is_set())
                except Exception:
                    pass
            with self.lock:
                self._items.clear()
                self._queued_ids.clear()
                self.p["current"] = None
                self.p["running"] = False
                self.p["finished"] = True
                self.p["cancelled"] = self.stop.is_set()

    def _download_one(self, sid: int, title: str, folder: Path, video: bool, cool: dict) -> str:
        part = folder / f"{sid}.osz.part"
        while True:
            all_404, primary_limited, last = True, False, ""
            for name, url_v, url_nv in MIRRORS:
                if self.stop.is_set():
                    return "cancelled"
                if time.time() < cool.get(name, 0):
                    all_404 = False
                    primary_limited |= name == MIRRORS[0][0]
                    continue
                url = (url_v if video else url_nv).format(id=sid)
                lim = limiter_for(url)
                if lim is not None:
                    skipped_mirror = False
                    while True:
                        ok_lim, delay = lim.try_acquire()
                        if ok_lim:
                            break
                        if delay > 1.5:
                            cool[name] = max(cool.get(name, 0), time.time() + delay)
                            all_404 = False
                            primary_limited |= name == MIRRORS[0][0]
                            skipped_mirror = True
                            break
                        with self.lock:
                            self.p["current"] = {"id": sid, "title": title, "mirror": name, "got": 0, "size": 0}
                        if self.stop.wait(delay):
                            return "cancelled"
                    if skipped_mirror:
                        continue
                with self.lock:
                    self.p["current"] = {"id": sid, "title": title, "mirror": name, "got": 0, "size": 0}
                status, info = self._fetch(url, part, sid)
                if status == "ok":
                    dest = folder / info
                    try:
                        if dest.exists():
                            dest.unlink()
                        part.replace(dest)
                    except OSError as e:
                        return f"file error: {e}"
                    n = dest.stat().st_size
                    self.p["ok"] += 1
                    self.p["bytes_done"] += n
                    self._log("ok", sid, title, f"{name} · {n / 1048576:.1f} MB")
                    return "ok"
                if status == "cancelled":
                    return "cancelled"
                if status == "429":
                    all_404 = False
                    cool[name] = time.time() + info
                    if lim:
                        lim.block_for(info)
                    primary_limited |= name == MIRRORS[0][0]
                elif status != "404":
                    all_404 = False
                    last = f"{name}: {status}"
            if all_404:
                return "missing"
            if primary_limited:
                wait = max(5, min(60, cool.get(MIRRORS[0][0], 0) - time.time() + 1))
                if not self._wait(wait, "rate_limit"):
                    return "cancelled"
                cool.clear()
                continue
            return last or "error"

    def _fetch(self, url: str, part: Path, sid: int):
        r = None
        try:
            r = session().get(url, stream=True, timeout=(15, 60), allow_redirects=True)
            with self.lock:
                self._active_resp = r
            if self.stop.is_set():
                raise InterruptedError
            if r.status_code == 429:
                return "429", retry_after(r, 60)
            if r.status_code == 404:
                return "404", None
            if r.status_code != 200:
                return f"HTTP {r.status_code}", None
            total = int(r.headers.get("Content-Length") or 0)
            with self.lock:
                if self.p["current"]:
                    self.p["current"]["size"] = total
            got = 0
            first = b""
            with open(part, "wb") as f:
                for chunk in r.iter_content(64 * 1024):
                    if self.stop.is_set():
                        raise InterruptedError
                    if not self.unpaused.is_set():
                        if not self._pause_point():
                            raise InterruptedError
                    if not chunk:
                        continue
                    if not first:
                        first = chunk[:2]
                    f.write(chunk)
                    got += len(chunk)
                    now = time.time()
                    self._speed_samples.append((now, len(chunk)))
                    with self.lock:
                        if self.p["current"]:
                            self.p["current"]["got"] = got
                        span = now - self._speed_samples[0][0]
                        if span > 0.5:
                            self.p["speed"] = sum(n for _, n in self._speed_samples) / span
            if got < 1000 or first != b"PK":
                part.unlink(missing_ok=True)
                return "not an .osz", None
            return "ok", filename_from_headers(r, sid)
        except InterruptedError:
            part.unlink(missing_ok=True)
            return "cancelled", None
        except (requests.RequestException, OSError) as e:
            part.unlink(missing_ok=True)
            if self.stop.is_set():
                return "cancelled", None
            return f"network: {type(e).__name__}", None
        finally:
            if r is not None:
                with self.lock:
                    if self._active_resp is r:
                        self._active_resp = None
                try:
                    r.close()
                except Exception:
                    pass
