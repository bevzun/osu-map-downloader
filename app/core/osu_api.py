"""Minimal osu! API v2 client (client-credentials, public data only)."""
from __future__ import annotations

import threading
import time

import requests

from .net import LIMITERS, retry_after, session

BASE = "https://osu.ppy.sh/api/v2"
TOKEN_URL = "https://osu.ppy.sh/oauth/token"


class ApiError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code  # bad_credentials | user_not_found | network | http


class OsuApi:
    def __init__(self, client_id: str, client_secret: str):
        self.client_id = str(client_id).strip()
        self.client_secret = client_secret.strip()
        self._token = ""
        self._exp = 0.0
        self._lock = threading.Lock()

    def _get_token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._exp - 60:
                return self._token
            try:
                r = session().post(TOKEN_URL, data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "grant_type": "client_credentials",
                    "scope": "public",
                }, timeout=20)
            except requests.RequestException as e:
                raise ApiError("network", str(e))
            if r.status_code in (400, 401):
                raise ApiError("bad_credentials")
            if r.status_code != 200:
                raise ApiError("http", f"token HTTP {r.status_code}")
            js = r.json()
            self._token = js["access_token"]
            self._exp = time.time() + int(js.get("expires_in", 3600))
            return self._token

    def get(self, path: str, params=None, stop: threading.Event | None = None):
        for attempt in range(5):
            if not LIMITERS["osu.ppy.sh"].wait(stop):
                raise ApiError("cancelled")
            try:
                r = session().get(BASE + path, params=params, timeout=30,
                                  headers={"Authorization": f"Bearer {self._get_token()}",
                                           "x-api-version": "20240529"})
            except requests.RequestException as e:
                if attempt == 4:
                    raise ApiError("network", str(e))
                time.sleep(2 + attempt * 2)
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code == 401:
                self._token = ""
                continue
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                LIMITERS["osu.ppy.sh"].block_for(retry_after(r, 30))
                continue
            if r.status_code >= 500:
                time.sleep(3 + attempt * 3)
                continue
            raise ApiError("http", f"HTTP {r.status_code}")
        raise ApiError("http", "too many retries")

    def check(self):
        self._token = ""
        self._get_token()

    def user(self, name: str) -> dict:
        name = name.strip().lstrip("@")
        if "osu.ppy.sh/" in name:
            name = name.split("?", 1)[0].split("#", 1)[0].rstrip("/")
            if "/users/" in name:
                name = name.split("/users/", 1)[-1].split("/", 1)[0]
            elif "/u/" in name:
                name = name.split("/u/", 1)[-1].split("/", 1)[0]
        js = None
        if name.isdigit():
            js = self.get(f"/users/{name}", {"key": "id"})
        if js is None:
            js = self.get(f"/users/{requests.utils.quote(name, safe='')}", {"key": "username"})
        if js is None:
            raise ApiError("user_not_found", name)
        return js

    def most_played(self, user_id: int, on_page=None, stop: threading.Event | None = None) -> list[dict]:
        """All beatmaps the user has ever played (any mode), with their playcount."""
        out: list[dict] = []
        offset, limit = 0, 100
        while True:
            page = self.get(f"/users/{user_id}/beatmapsets/most_played",
                            {"limit": limit, "offset": offset}, stop) or []
            out.extend(page)
            if on_page:
                on_page(len(out))
            if len(page) < limit:
                return out
            offset += limit

    def beatmapset(self, set_id: int, stop: threading.Event | None = None) -> dict | None:
        return self.get(f"/beatmapsets/{set_id}", None, stop)
