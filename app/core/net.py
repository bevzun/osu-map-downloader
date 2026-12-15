"""HTTP helpers: shared session, per-host rate limiting, mirror definitions."""
from __future__ import annotations

import re
import threading
import time
from urllib.parse import unquote, urlparse

import requests

from .paths import APP_TITLE, APP_VERSION

USER_AGENT = f"{APP_TITLE.replace(' ', '-')}/{APP_VERSION}"

_local = threading.local()


def session() -> requests.Session:
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers["User-Agent"] = USER_AGENT
        _local.s = s
    return s


class RateLimiter:
    """Simple sliding-window limiter: at most `per_minute` calls in any 60 s window."""

    def __init__(self, per_minute: int, min_gap: float = 0.25):
        self.per_minute = per_minute
        self.min_gap = min_gap
        self.calls: list[float] = []
        self.lock = threading.Lock()
        self.blocked_until = 0.0

    def block_for(self, seconds: float):
        with self.lock:
            self.blocked_until = max(self.blocked_until, time.time() + seconds)

    def try_acquire(self) -> tuple[bool, float]:
        """Try to claim a request slot immediately; returns (acquired, suggested_wait_seconds)."""
        with self.lock:
            now = time.time()
            self.calls = [t for t in self.calls if now - t < 60]
            if now < self.blocked_until:
                return False, self.blocked_until - now
            if len(self.calls) >= self.per_minute:
                return False, 60 - (now - self.calls[0]) + 0.05
            if self.calls and now - self.calls[-1] < self.min_gap:
                return False, self.min_gap - (now - self.calls[-1])
            self.calls.append(now)
            return True, 0.0

    def wait(self, stop: threading.Event | None = None) -> bool:
        """Block until a call is allowed. Returns False if `stop` was set while waiting."""
        while True:
            ok, delay = self.try_acquire()
            if ok:
                return True
            if stop is not None:
                if stop.wait(min(delay, 1.0)):
                    return False
            else:
                time.sleep(min(delay, 1.0))


# osu.direct allows 120 requests/minute per IP for everything (metadata, HEAD, downloads).
LIMITERS: dict[str, RateLimiter] = {
    "osu.direct": RateLimiter(112, min_gap=0.22),
    "osu.ppy.sh": RateLimiter(60, min_gap=0.25),
    "osu.ppy.sh.osu": RateLimiter(120, min_gap=0.22),
}


def limiter_for(url: str) -> RateLimiter | None:
    host = urlparse(url).hostname or ""
    for k, v in LIMITERS.items():
        if host.endswith(k):
            return v
    return None


def retry_after(resp: requests.Response, default: int = 60) -> int:
    for h in ("Retry-After", "X-RateLimit-Reset", "RateLimit-Reset"):
        v = resp.headers.get(h)
        if v and v.strip().isdigit():
            return max(1, int(v.strip()))
    return default


# ---------------------------------------------------------------- mirrors
# (name, url with video, url without video)
MIRRORS = [
    ("osu.direct", "https://osu.direct/api/d/{id}", "https://osu.direct/api/d/{id}?noVideo=1"),
    ("nerinyan", "https://api.nerinyan.moe/d/{id}", "https://api.nerinyan.moe/d/{id}?noVideo=true"),
    ("beatconnect", "https://beatconnect.io/b/{id}/", "https://beatconnect.io/b/{id}/?novideo=1"),
    ("sayobot", "https://dl.sayobot.cn/beatmaps/download/full/{id}", "https://dl.sayobot.cn/beatmaps/download/novideo/{id}"),
]

META_URL = "https://osu.direct/api/v2/s/{id}"

_INVALID = set('<>:"/\\|?*') | {chr(i) for i in range(32)}


def filename_from_headers(resp: requests.Response, set_id: int) -> str:
    cd = resp.headers.get("Content-Disposition", "")
    m = re.search(r"filename\*\s*=\s*(?:utf-8'')?\"?([^\";]+)", cd, re.I) or re.search(r'filename\s*=\s*"?([^";]+)', cd, re.I)
    name = f"{set_id}.osz"
    if m:
        x = unquote(m.group(1)).strip()
        x = re.sub(rf"^n(?={set_id})", "", x)
        x = "".join("_" if c in _INVALID else c for c in x).strip(" .")
        if not x.startswith(str(set_id)):
            x = f"{set_id} {x}"
        if not x.lower().endswith(".osz"):
            x += ".osz"
        name = x[:180]
    return name
