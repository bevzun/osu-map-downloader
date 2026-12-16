"""Scan osu! (stable) local installed library via osu!.db + Songs folder fallback."""
from __future__ import annotations

import math
import os
import re
import struct
import zlib
from pathlib import Path

from .songs import _ID

_MAX_BEATMAPS = 500_000
_MAX_STAR_PAIRS = 2_000
_MAX_TIMING_POINTS = 500_000

_RANKED_STATUS_MAP = {
    4: "ranked",
    5: "ranked",
    6: "qualified",
    7: "loved",
    2: "pending",
}

_OSU_HEADER_FIELDS = {
    "mode": re.compile(r"^Mode:\s*(\d+)\s*$"),
    "title": re.compile(r"^Title:\s*(.*)$"),
    "artist": re.compile(r"^Artist:\s*(.*)$"),
    "creator": re.compile(r"^Creator:\s*(.*)$"),
    "version": re.compile(r"^Version:\s*(.*)$"),
    "bid": re.compile(r"^BeatmapID:\s*(-?\d+)\s*$"),
    "sid": re.compile(r"^BeatmapSetID:\s*(-?\d+)\s*$"),
}


def osu_db_path(songs_dir: str | Path | None) -> Path | None:
    """Return path to osu!.db next to the configured osu!/Songs directory."""
    if not songs_dir:
        return None
    p = Path(songs_dir)
    if not str(p).strip():
        return None
    return p.resolve().parent / "osu!.db"


def _read_uleb128(data: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("Truncated ULEB128 in osu!.db")
        b = data[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return val, pos
        shift += 7
        if shift > 35:
            raise ValueError("Overflow in ULEB128")


def _read_osu_string(data: bytes, pos: int) -> tuple[str, int]:
    if pos >= len(data):
        raise ValueError("Truncated string marker in osu!.db")
    marker = data[pos]
    pos += 1
    if marker == 0x00:
        return "", pos
    if marker != 0x0B:
        raise ValueError(f"Unexpected osu! string marker 0x{marker:02x}")
    length, pos = _read_uleb128(data, pos)
    end = pos + length
    if end > len(data):
        raise ValueError("Truncated string payload in osu!.db")
    return data[pos:end].decode("utf-8", errors="replace"), end


def _safe_sr(val: float) -> float:
    if not math.isfinite(val) or val < 0 or val > 1000:
        return 0.0
    return round(float(val), 2)


def _negative_folder_id(folder_name: str) -> int:
    crc = zlib.crc32(folder_name.lower().encode("utf-8")) & 0x7FFFFFFF
    return -(crc or 1)


def parse_osu_db(db_path: Path) -> list[dict]:
    """Parse osu!.db binary database into a flat list of beatmap entries."""
    data = db_path.read_bytes()
    if len(data) < 22:
        raise ValueError("osu!.db header too short")

    version, _folder_count = struct.unpack_from("<ii", data, 0)
    pos = 8
    pos += 1 + 8  # account_unlocked (<B) + unlock_date (<q)
    _player_name, pos = _read_osu_string(data, pos)
    if pos + 4 > len(data):
        raise ValueError("Truncated num_beatmaps in osu!.db")
    (num_beatmaps,) = struct.unpack_from("<i", data, pos)
    pos += 4
    if num_beatmaps < 0 or num_beatmaps > _MAX_BEATMAPS:
        raise ValueError(f"Invalid num_beatmaps in osu!.db: {num_beatmaps}")

    entries: list[dict] = []
    for _ in range(num_beatmaps):
        if version < 20191106:
            if pos + 4 > len(data):
                raise ValueError("Truncated entry size in osu!.db")
            pos += 4

        artist, pos = _read_osu_string(data, pos)
        _artist_u, pos = _read_osu_string(data, pos)
        title, pos = _read_osu_string(data, pos)
        _title_u, pos = _read_osu_string(data, pos)
        creator, pos = _read_osu_string(data, pos)
        version_name, pos = _read_osu_string(data, pos)
        _audio_file, pos = _read_osu_string(data, pos)
        md5, pos = _read_osu_string(data, pos)
        osu_file, pos = _read_osu_string(data, pos)

        if pos + 1 + 6 + 8 > len(data):
            raise ValueError("Truncated beatmap metrics in osu!.db")
        ranked_status = data[pos]
        pos += 1
        pos += 6  # circles, sliders, spinners (<HHH)
        pos += 8  # last_modified (<q)

        # Difficulty attributes + slider velocity
        pos += 4 if version < 20140609 else 16
        pos += 8  # float64 slider_velocity
        if pos > len(data):
            raise ValueError("Truncated beatmap difficulty block in osu!.db")

        stars_by_mode: list[dict[int, float]] = [{}, {}, {}, {}]
        if version >= 20140609:
            for mode_idx in range(4):
                if pos + 4 > len(data):
                    raise ValueError("Truncated star rating pair count in osu!.db")
                (pair_count,) = struct.unpack_from("<i", data, pos)
                pos += 4
                if pair_count < 0 or pair_count > _MAX_STAR_PAIRS:
                    raise ValueError(f"Invalid star pair count: {pair_count}")
                for _p in range(pair_count):
                    if pos + 6 > len(data):
                        raise ValueError("Truncated star pair header in osu!.db")
                    tag1 = data[pos]
                    if tag1 != 0x08:
                        raise ValueError(f"Unexpected mods tag 0x{tag1:02x}")
                    (mods,) = struct.unpack_from("<i", data, pos + 1)
                    tag2 = data[pos + 5]
                    pos += 6
                    if tag2 == 0x0C:
                        if pos + 4 > len(data):
                            raise ValueError("Truncated float32 SR in osu!.db")
                        (val,) = struct.unpack_from("<f", data, pos)
                        pos += 4
                    elif tag2 == 0x0D:
                        if pos + 8 > len(data):
                            raise ValueError("Truncated float64 SR in osu!.db")
                        (val,) = struct.unpack_from("<d", data, pos)
                        pos += 8
                    else:
                        raise ValueError(f"Unexpected SR tag 0x{tag2:02x}")
                    stars_by_mode[mode_idx][mods] = val

        if pos + 16 > len(data):
            raise ValueError("Truncated beatmap time block in osu!.db")
        drain_time, total_time_ms, _preview_time, tp_count = struct.unpack_from("<iiii", data, pos)
        pos += 16
        if tp_count < 0 or tp_count > _MAX_TIMING_POINTS:
            raise ValueError(f"Invalid timing point count: {tp_count}")
        pos += tp_count * 17

        if pos + 12 + 10 + 1 > len(data):
            raise ValueError("Truncated beatmap ID block in osu!.db")
        beatmap_id, beatmapset_id, _thread_id = struct.unpack_from("<iii", data, pos)
        pos += 12
        pos += 4 + 2 + 4  # grades (4) + local_offset (2) + stack_leniency (4)
        mode = data[pos]
        pos += 1
        mode = mode if 0 <= mode <= 3 else 0

        _source, pos = _read_osu_string(data, pos)
        _tags, pos = _read_osu_string(data, pos)
        if pos + 2 > len(data):
            raise ValueError("Truncated online offset in osu!.db")
        pos += 2  # online_offset
        _title_font, pos = _read_osu_string(data, pos)
        if pos + 1 + 8 + 1 > len(data):
            raise ValueError("Truncated unplayed/last_played in osu!.db")
        pos += 1  # unplayed
        (last_played,) = struct.unpack_from("<q", data, pos)
        pos += 8
        pos += 1  # is_osz2

        folder_name, pos = _read_osu_string(data, pos)
        tail_skip = 8 + 5 + (2 if version < 20140609 else 0) + 4 + 1
        if pos + tail_skip > len(data):
            raise ValueError("Truncated beatmap tail in osu!.db")
        pos += tail_skip

        nm_sr = _safe_sr(stars_by_mode[mode].get(0, 0.0))
        length_sec = max(0, int(round(total_time_ms / 1000.0))) if total_time_ms > 0 else max(0, int(drain_time))
        entries.append({
            "sid": int(beatmapset_id),
            "bid": max(0, int(beatmap_id)),
            "artist": artist,
            "title": title,
            "creator": creator,
            "v": version_name or "Normal",
            "m": mode,
            "status": _RANKED_STATUS_MAP.get(ranked_status, "graveyard"),
            "sr": nm_sr,
            "len": length_sec,
            "last_played": max(0, int(last_played)),
            "folder": folder_name,
            "osu_file": osu_file,
            "md5": md5.lower(),
        })

    return entries


def _scan_osu_folder(folder_path: Path, folder_name: str) -> list[dict]:
    """Scan a single beatmapset directory's .osu headers as fallback when absent from osu!.db."""
    entries: list[dict] = []
    dir_m = _ID.match(folder_name)
    folder_sid = int(dir_m.group(1)) if dir_m else 0
    try:
        with os.scandir(folder_path) as it:
            osu_files = [e for e in it if e.is_file() and e.name.lower().endswith(".osu")]
    except OSError:
        return entries

    for e in osu_files:
        mode = 0
        title = ""
        artist = ""
        creator = ""
        version_name = ""
        bid = 0
        sid = 0
        try:
            with open(e.path, "r", encoding="utf-8", errors="ignore") as f:
                for i, line in enumerate(f):
                    if i >= 80:
                        break
                    s = line.strip()
                    if s == "[HitObjects]" or s == "[TimingPoints]":
                        break
                    for key, rx in _OSU_HEADER_FIELDS.items():
                        m = rx.match(s)
                        if not m:
                            continue
                        val = m.group(1).strip()
                        if key == "mode":
                            mode = int(val)
                            mode = mode if 0 <= mode <= 3 else 0
                        elif key == "title":
                            title = val
                        elif key == "artist":
                            artist = val
                        elif key == "creator":
                            creator = val
                        elif key == "version":
                            version_name = val
                        elif key == "bid":
                            bid = max(0, int(val))
                        elif key == "sid":
                            sid = int(val)
        except OSError:
            continue

        resolved_sid = sid if sid > 0 else folder_sid
        entries.append({
            "sid": resolved_sid,
            "bid": bid,
            "artist": artist,
            "title": title or folder_name,
            "creator": creator,
            "v": version_name or Path(e.name).stem,
            "m": mode,
            "status": "graveyard",
            "sr": 0.0,
            "len": 0,
            "last_played": 0,
            "folder": folder_name,
            "osu_file": e.name,
            "md5": "",
        })
    return entries


def _clone_set_shallow(s: dict) -> dict:
    return {
        "id": int(s["id"]),
        "artist": s.get("artist", ""),
        "title": s.get("title", ""),
        "creator": s.get("creator", ""),
        "status": s.get("status", "graveyard"),
        "video": bool(s.get("video", False)),
        "plays": 0,
        "last_played": 0,
        "diffs": [dict(d, p=0) for d in (s.get("diffs") or [])],
        "full": True,
    }


def scan_local_sets(
    songs_dir: str | Path | None,
    meta_cache=None,
    source_sets: dict[int, dict] | None = None,
) -> dict[int, dict]:
    """Build local Library.sets map from osu!.db plus any unindexed Songs/ folders or .osz archives."""
    if not songs_dir:
        return {}
    root = Path(songs_dir)
    if not root.is_dir():
        return {}

    existing_dirs: dict[str, tuple[str, Path]] = {}
    osz_ids: set[int] = set()
    try:
        with os.scandir(root) as it:
            for e in it:
                if e.is_dir():
                    if e.name.lower() != "failed":
                        existing_dirs[e.name.lower()] = (e.name, Path(e.path))
                elif e.is_file() and e.name.lower().endswith(".osz"):
                    m = _ID.match(e.name)
                    if m:
                        osz_ids.add(int(m.group(1)))
    except OSError:
        return {}

    db_entries: list[dict] = []
    db_file = osu_db_path(root)
    if db_file and db_file.is_file():
        try:
            db_entries = parse_osu_db(db_file)
        except Exception:
            db_entries = []

    raw_entries: list[dict] = []
    indexed_folders: set[str] = set()
    for ent in db_entries:
        fkey = (ent.get("folder") or "").strip().lower()
        if existing_dirs and fkey not in existing_dirs:
            continue
        if fkey:
            indexed_folders.add(fkey)
        raw_entries.append(ent)

    for fkey, (fname, fpath) in existing_dirs.items():
        if fkey in indexed_folders:
            continue
        raw_entries.extend(_scan_osu_folder(fpath, fname))

    sets: dict[int, dict] = {}
    seen_diffs: dict[int, set[tuple]] = {}
    src_map = source_sets or {}
    meta_map = getattr(meta_cache, "sets", {}) or {}

    for ent in raw_entries:
        sid = int(ent.get("sid") or 0)
        folder = str(ent.get("folder") or "")
        if sid <= 0:
            if folder:
                m_dir = _ID.match(folder)
                sid = int(m_dir.group(1)) if m_dir else _negative_folder_id(folder)
            else:
                continue

        cur = sets.get(sid)
        if cur is None:
            cur = sets[sid] = {
                "id": sid,
                "artist": ent.get("artist", ""),
                "title": ent.get("title", "") or folder or f"#{sid}",
                "creator": ent.get("creator", ""),
                "status": ent.get("status", "graveyard"),
                "video": False,
                "plays": 0,
                "last_played": 0,
                "folder": folder,
                "diffs": [],
                "full": True,
            }
            seen_diffs[sid] = set()
        else:
            if not cur["artist"] and ent.get("artist"):
                cur["artist"] = ent["artist"]
            if not cur["creator"] and ent.get("creator"):
                cur["creator"] = ent["creator"]
            if not cur["folder"] and folder:
                cur["folder"] = folder
            if cur["status"] == "graveyard" and ent.get("status") != "graveyard":
                cur["status"] = ent["status"]

        lp = int(ent.get("last_played") or 0)
        if lp > cur["last_played"]:
            cur["last_played"] = lp

        bid = int(ent.get("bid") or 0)
        osu_file = str(ent.get("osu_file") or "")
        ver = str(ent.get("v") or "Normal")
        dedup_key = ("bid", bid) if bid > 0 else ("file", osu_file.lower() or ver.lower())
        if dedup_key in seen_diffs[sid]:
            continue
        seen_diffs[sid].add(dedup_key)

        diff = {
            "id": bid,
            "v": ver,
            "m": int(ent.get("m") or 0),
            "sr": float(ent.get("sr") or 0.0),
            "len": int(ent.get("len") or 0),
            "p": 0,
        }
        if osu_file:
            diff["osu_file"] = osu_file
        cur["diffs"].append(diff)

    for sid, cur in sets.items():
        if sid <= 0:
            continue
        ref = src_map.get(sid) or meta_map.get(sid)
        if not ref:
            continue
        if ref.get("video"):
            cur["video"] = True
        if cur["status"] == "graveyard" and ref.get("status") and ref["status"] != "graveyard":
            cur["status"] = ref["status"]
        ref_by_id = {int(d["id"]): d for d in (ref.get("diffs") or []) if d.get("id")}
        for d in cur["diffs"]:
            rd = ref_by_id.get(int(d.get("id") or 0))
            if not rd:
                continue
            if not d["sr"] and rd.get("sr"):
                d["sr"] = float(rd["sr"])
            if not d["len"] and rd.get("len"):
                d["len"] = int(rd["len"])
            if not d.get("st") and rd.get("st"):
                d["st"] = list(rd["st"])
            if not d.get("bf") and rd.get("bf"):
                d["bf"] = list(rd["bf"])

    for sid in osz_ids:
        if sid in sets:
            continue
        ref = src_map.get(sid) or meta_map.get(sid)
        if ref:
            sets[sid] = _clone_set_shallow(ref)

    return sets
