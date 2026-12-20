"""Read and safely update osu!'s binary collection.db (with backups and osu!.exe check)."""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import struct
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

from .songs import _ID, _set_id_from_osu

DEFAULT_DB_VERSION = 20250101
_MD5_RE = re.compile(r"^[0-9a-f]{32}$")
_BEATMAP_ID_RE = re.compile(rb"^BeatmapID:\s*(\d+)\s*$", re.M)
_VERSION_RE = re.compile(rb"^Version:\s*(.+?)\s*$", re.M)


# ---------------------------------------------------------------- binary codec
def _read_uleb128(data: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("Truncated ULEB128 in collection.db")
        b = data[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return val, pos
        shift += 7
        if shift > 35:
            raise ValueError("Overflow in ULEB128")


def _write_uleb128(n: int) -> bytes:
    if n < 0:
        raise ValueError("ULEB128 cannot encode negative integer")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _read_osu_string(data: bytes, pos: int) -> tuple[str, int]:
    if pos >= len(data):
        raise ValueError("Truncated string marker in collection.db")
    marker = data[pos]
    pos += 1
    if marker == 0x00:
        return "", pos
    if marker != 0x0B:
        raise ValueError(f"Unexpected osu! string marker 0x{marker:02x}")
    length, pos = _read_uleb128(data, pos)
    end = pos + length
    if end > len(data):
        raise ValueError("Truncated string payload in collection.db")
    return data[pos:end].decode("utf-8", errors="replace"), end


def _write_osu_string(text: str) -> bytes:
    if not text:
        return b"\x00"
    raw = text.encode("utf-8")
    return b"\x0b" + _write_uleb128(len(raw)) + raw


def read_collection_db(path: Path) -> tuple[int, list[tuple[str, list[str]]]]:
    """Read osu! collection.db -> (version, [(name, [md5, ...]), ...])."""
    if not path.is_file():
        return DEFAULT_DB_VERSION, []
    data = path.read_bytes()
    if not data:
        return DEFAULT_DB_VERSION, []
    if len(data) < 8:
        raise ValueError("collection.db header too short")
    version, count = struct.unpack_from("<ii", data, 0)
    pos = 8
    cols: list[tuple[str, list[str]]] = []
    for _ in range(max(0, count)):
        name, pos = _read_osu_string(data, pos)
        if pos + 4 > len(data):
            raise ValueError("Truncated collection count")
        (n_maps,) = struct.unpack_from("<i", data, pos)
        pos += 4
        hashes: list[str] = []
        for _ in range(max(0, n_maps)):
            h, pos = _read_osu_string(data, pos)
            if h:
                hashes.append(h.lower())
        cols.append((name, hashes))
    return version, cols


def serialize_collection_db(version: int, collections: list[tuple[str, list[str]]]) -> bytes:
    buf = bytearray()
    buf += struct.pack("<ii", int(version), len(collections))
    for name, hashes in collections:
        buf += _write_osu_string(str(name))
        buf += struct.pack("<i", len(hashes))
        for h in hashes:
            buf += _write_osu_string(str(h))
    return bytes(buf)


def write_collection_db(path: Path, version: int, collections: list[tuple[str, list[str]]]):
    """Validate, back up existing collection.db, and write atomically."""
    raw = serialize_collection_db(version, collections)
    # Round-trip sanity check before touching the user's file
    if len(raw) < 8:
        raise ValueError("Serialized collection.db unexpectedly empty")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        orig = path.with_name("collection.db.orig.bak")
        if not orig.exists():
            shutil.copy2(path, orig)
        shutil.copy2(path, path.with_name("collection.db.bak"))
    tmp = path.with_name("collection.db.tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, path)


def merge_collection(
    collections: list[tuple[str, list[str]]],
    name: str,
    hashes: list[str],
    replace: bool = False,
) -> tuple[list[tuple[str, list[str]]], int, int]:
    """Add/merge or replace `name` with normalized unique MD5 hashes.

    Returns (updated_collections, added_count, total_count_in_collection).
    """
    clean_hashes: list[str] = []
    seen_new: set[str] = set()
    for h in hashes:
        hn = str(h).strip().lower()
        if _MD5_RE.match(hn) and hn not in seen_new:
            seen_new.add(hn)
            clean_hashes.append(hn)

    out: list[tuple[str, list[str]]] = []
    found = False
    added = 0
    total = 0

    for existing_name, existing_hashes in collections:
        if existing_name == name and not found:
            found = True
            if replace:
                merged = list(clean_hashes)
                added = len(merged)
            else:
                merged = list(existing_hashes)
                seen_existing = {x.lower() for x in merged}
                for hn in clean_hashes:
                    if hn not in seen_existing:
                        seen_existing.add(hn)
                        merged.append(hn)
                        added += 1
            total = len(merged)
            out.append((existing_name, merged))
        else:
            out.append((existing_name, list(existing_hashes)))

    if not found:
        added = len(clean_hashes)
        total = len(clean_hashes)
        out.append((name, clean_hashes))

    return out, added, total


# ---------------------------------------------------------------- helpers
def collection_db_path(songs_dir: str | Path | None) -> Path | None:
    if not songs_dir:
        return None
    p = Path(songs_dir)
    if not str(p).strip():
        return None
    return p.resolve().parent / "collection.db"


def is_osu_running() -> bool:
    """Return True if osu!.exe is currently running on Windows (no subprocess spawned)."""
    if sys.platform != "win32":
        return False

    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (None, 0, INVALID_HANDLE_VALUE):
        return False
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() == "osu!.exe":
                return True
            ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
        return False
    finally:
        kernel32.CloseHandle(snap)


def _osu_id_and_version(raw: bytes) -> tuple[int | None, str]:
    head = b"\n".join(raw.splitlines()[:60])
    bid = None
    m_id = _BEATMAP_ID_RE.search(head)
    if m_id:
        try:
            bid = int(m_id.group(1))
        except ValueError:
            bid = None
    ver = ""
    m_ver = _VERSION_RE.search(head)
    if m_ver:
        ver = m_ver.group(1).decode("utf-8", errors="ignore").strip()
    return bid, ver


def _diff_wanted(raw: bytes, spec: dict, only_matching: bool) -> bool:
    if not only_matching:
        return True
    ids = spec.get("ids") or set()
    versions = {str(v).strip().lower() for v in (spec.get("versions") or set()) if str(v).strip()}
    if not ids and not versions:
        return True
    bid, ver = _osu_id_and_version(raw)
    if bid is not None and bid in ids:
        return True
    if ver and ver.lower() in versions:
        return True
    return False


def extract_hashes_for_sets(
    songs_dir: str | Path,
    set_specs: dict[int, dict],
    only_matching: bool = True,
) -> dict:
    """Scan Songs/ (folders + .osz archives) and compute MD5 hashes for matching diffs."""
    folder = Path(songs_dir)
    if not set_specs or not folder.is_dir():
        return {"hashes": [], "sets_found": 0, "sets_missing": len(set_specs)}

    target_ids = set(set_specs.keys())
    dirs: dict[int, list[Path]] = defaultdict(list)
    oszs: dict[int, list[Path]] = defaultdict(list)

    try:
        with os.scandir(folder) as it:
            for e in it:
                m = _ID.match(e.name)
                if m:
                    sid = int(m.group(1))
                    if sid not in target_ids:
                        continue
                    if e.is_dir():
                        dirs[sid].append(Path(e.path))
                    elif e.name.lower().endswith(".osz"):
                        oszs[sid].append(Path(e.path))
                elif e.is_dir() and e.name.lower() != "failed":
                    sid = _set_id_from_osu(Path(e.path))
                    if sid in target_ids:
                        dirs[sid].append(Path(e.path))
    except OSError:
        pass

    hashes: list[str] = []
    seen_hashes: set[str] = set()
    found_sids: set[int] = set()

    def add_osu_bytes(sid: int, raw: bytes, spec: dict):
        if _diff_wanted(raw, spec, only_matching):
            md5 = hashlib.md5(raw).hexdigest().lower()
            found_sids.add(sid)
            if md5 not in seen_hashes:
                seen_hashes.add(md5)
                hashes.append(md5)

    for sid, spec in set_specs.items():
        # Prefer unpacked directories (osu! stable moves .osz -> folder after import)
        for d in dirs.get(sid, ()):
            try:
                with os.scandir(d) as sub:
                    for f in sub:
                        if f.is_file() and f.name.lower().endswith(".osu"):
                            try:
                                add_osu_bytes(sid, Path(f.path).read_bytes(), spec)
                            except OSError:
                                continue
            except OSError:
                continue

        if sid not in found_sids:
            for oz in oszs.get(sid, ()):
                try:
                    with zipfile.ZipFile(oz, "r") as zf:
                        for info in zf.infolist():
                            if info.filename.lower().endswith(".osu") and not info.is_dir():
                                try:
                                    add_osu_bytes(sid, zf.read(info.filename), spec)
                                except Exception:
                                    continue
                except Exception:
                    continue

    return {
        "hashes": hashes,
        "sets_found": len(found_sids),
        "sets_missing": len(set_specs) - len(found_sids),
    }


def update_osu_collection(
    songs_dir: str | Path | None,
    name: str,
    set_specs: dict[int, dict],
    *,
    only_matching: bool = True,
    replace: bool = False,
) -> dict:
    """Create or update a named collection in osu!'s collection.db."""
    if not songs_dir or not Path(songs_dir).is_dir():
        return {"ok": False, "error": "no_folder"}
    clean_name = str(name or "").strip()
    if not clean_name:
        return {"ok": False, "error": "empty_name"}
    if is_osu_running():
        return {"ok": False, "error": "osu_running"}

    extracted = extract_hashes_for_sets(songs_dir, set_specs, only_matching=only_matching)
    if not extracted["hashes"]:
        return {
            "ok": False,
            "error": "no_maps",
            "sets_found": extracted["sets_found"],
            "sets_missing": extracted["sets_missing"],
        }

    db_path = collection_db_path(songs_dir)
    assert db_path is not None
    try:
        version, cols = read_collection_db(db_path)
        updated, added, total = merge_collection(cols, clean_name, extracted["hashes"], replace=replace)
        write_collection_db(db_path, version, updated)
    except Exception as exc:
        return {"ok": False, "error": "db_error", "detail": str(exc)}

    return {
        "ok": True,
        "name": clean_name,
        "added": added,
        "total": total,
        "sets_found": extracted["sets_found"],
        "sets_missing": extracted["sets_missing"],
        "db_path": str(db_path),
    }
