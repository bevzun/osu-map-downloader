"""User settings stored in %APPDATA%. The API secret is encrypted with Windows DPAPI
(only the same Windows user on the same PC can decrypt it)."""
from __future__ import annotations

import base64
import ctypes
import json
import sys
import threading
from ctypes import wintypes

from .paths import data_dir

_lock = threading.Lock()


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _to_blob(data: bytes):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(data: bytes, encrypt: bool) -> bytes:
    inp, _keep = _to_blob(data)
    out = _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if encrypt else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(inp), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("DPAPI call failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def protect(text: str) -> str:
    if not text:
        return ""
    if sys.platform != "win32":
        return "plain:" + base64.b64encode(text.encode()).decode()
    return base64.b64encode(_dpapi(text.encode("utf-8"), True)).decode()


def unprotect(blob: str) -> str:
    if not blob:
        return ""
    try:
        if blob.startswith("plain:"):
            return base64.b64decode(blob[6:]).decode()
        return _dpapi(base64.b64decode(blob), False).decode("utf-8")
    except Exception:
        return ""


DEFAULTS = {
    "lang": "uk",
    "client_id": "",
    "client_secret_enc": "",
    "songs_dir": "",
    "last_player": "",
    "filters": None,
    "auto_collection": False,
    "check_updates": True,
    "skipped_version": "",
}


class Settings:
    def __init__(self):
        self.path = data_dir() / "settings.json"
        self.data = dict(DEFAULTS)
        try:
            self.data.update(json.loads(self.path.read_text("utf-8")))
        except Exception:
            pass

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, **kw):
        with _lock:
            self.data.update(kw)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), "utf-8")
            tmp.replace(self.path)

    @property
    def client_secret(self) -> str:
        return unprotect(self.data.get("client_secret_enc", ""))

    def set_credentials(self, client_id: str, secret: str):
        self.set(client_id=client_id.strip(), client_secret_enc=protect(secret.strip()))

    def has_credentials(self) -> bool:
        return bool(self.data.get("client_id")) and bool(self.client_secret)
