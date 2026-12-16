"""Local difficulty & PP calculator powered by rosu-pp-py (works without an osu! API key)."""
from __future__ import annotations

import math
import os
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
import rosu_pp_py as rosu

from .net import LIMITERS, retry_after, session
from .paths import data_dir
from .style_calc import analyze_osu_style, style_dict

VALID_MODS = ("HD", "HR", "DT", "EZ", "HT", "FL")
MOD_BITS = {"EZ": 2, "HD": 8, "HR": 16, "DT": 64, "HT": 256, "FL": 1024}
ACCURACIES = (95, 98, 99, 100)

_OSU_CACHE_LIMIT = 500
_RES_CACHE_LIMIT = 4000
_BEATMAP_ID_RE = re.compile(rb"^BeatmapID:\s*(\d+)\s*$", re.M)
_VERSION_RE = re.compile(rb"^Version:\s*(.+?)\s*$", re.M)


def normalize_mods(mods) -> tuple[list[str], int]:
    """Normalize mod list/string into canonical ordered acronyms + osu! bitmask."""
    tokens: list[str] = []
    if isinstance(mods, str):
        raw = mods.strip().upper()
        if "," in raw or " " in raw:
            tokens = [p for p in re.split(r"[\s,]+", raw) if p]
        else:
            tokens = [raw[i:i + 2] for i in range(0, len(raw), 2)]
    elif mods:
        tokens = [str(m).strip().upper() for m in mods if str(m).strip()]

    active: list[str] = []
    for tok in tokens:
        if tok not in VALID_MODS:
            continue
        if tok == "DT" and "HT" in active:
            active.remove("HT")
        elif tok == "HT" and "DT" in active:
            active.remove("DT")
        elif tok == "HR" and "EZ" in active:
            active.remove("EZ")
        elif tok == "EZ" and "HR" in active:
            active.remove("HR")
        if tok not in active:
            active.append(tok)

    order = {m: i for i, m in enumerate(VALID_MODS)}
    ordered = sorted(active, key=lambda m: order[m])
    bits = sum(MOD_BITS[m] for m in ordered)
    return ordered, bits


def sr_mods_key(mods) -> tuple[str, int]:
    """Return canonical SR-affecting mod key ('NM' or e.g. 'DT', 'HRDT') and bitmask (HD stripped)."""
    ordered, _ = normalize_mods(mods)
    sr_mods = [m for m in ordered if m != "HD"]
    if not sr_mods:
        return "NM", 0
    return "".join(sr_mods), sum(MOD_BITS[m] for m in sr_mods)


def estimate_sr_for_mods(base_sr: float, mods) -> float:
    """Quick pre-rosu SR estimate by mod multipliers until exact calculation finishes."""
    sr_key, _ = sr_mods_key(mods)
    sr = float(base_sr or 0.0)
    if sr_key == "NM" or sr <= 0.0:
        return round(sr, 2)
    mult = 1.0
    if "DT" in sr_key:
        mult *= 1.44
    elif "HT" in sr_key:
        mult *= 0.74
    if "HR" in sr_key:
        mult *= 1.07
    elif "EZ" in sr_key:
        mult *= 0.85
    if "FL" in sr_key:
        mult *= 1.12
    return round(sr * mult, 2)


def calc_sr_from_bytes(raw_bytes: bytes | None, mod_bits: int) -> float | None:
    """Compute exact rosu-pp-py star rating for raw .osu bytes and mod bitmask."""
    if not _is_valid_osu(raw_bytes):
        return None
    try:
        bm = rosu.Beatmap(bytes=raw_bytes)
        if bm.is_suspicious():
            return None
        da = rosu.Difficulty(mods=mod_bits, lazer=False).calculate(bm)
        return round(_safe_float(getattr(da, "stars", 0.0), 0.0), 2)
    except Exception:
        return None


def _is_valid_osu(raw: bytes | None) -> bool:
    return bool(raw and b"osu file format" in raw[:256])


def _safe_float(val, default: float = 0.0) -> float:
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return default


def _safe_int(val, default: int = 0) -> int:
    f = _safe_float(val, float(default))
    return int(round(f))


class PPCalculator:
    """Thread-safe .osu resolver + rosu-pp-py calculator with bounded LRU caches."""

    def __init__(self):
        self._lock = threading.Lock()
        self._osu_cache: OrderedDict[int, bytes] = OrderedDict()
        self._res_cache: OrderedDict[tuple[int, tuple[str, ...]], dict] = OrderedDict()

    def _cache_osu_get(self, beatmap_id: int) -> bytes | None:
        with self._lock:
            raw = self._osu_cache.get(beatmap_id)
            if raw is not None:
                self._osu_cache.move_to_end(beatmap_id)
            return raw

    def _cache_osu_put(self, beatmap_id: int, raw: bytes):
        with self._lock:
            self._osu_cache[beatmap_id] = raw
            self._osu_cache.move_to_end(beatmap_id)
            while len(self._osu_cache) > _OSU_CACHE_LIMIT:
                self._osu_cache.popitem(last=False)

    def _cache_res_get(self, key: tuple[int, tuple[str, ...]]) -> dict | None:
        with self._lock:
            res = self._res_cache.get(key)
            if res is not None:
                self._res_cache.move_to_end(key)
            return res

    def _cache_res_put(self, key: tuple[int, tuple[str, ...]], res: dict):
        with self._lock:
            self._res_cache[key] = res
            self._res_cache.move_to_end(key)
            while len(self._res_cache) > _RES_CACHE_LIMIT:
                self._res_cache.popitem(last=False)

    def find_in_set_dirs(self, set_dirs: list[Path], beatmap_id: int, version: str) -> bytes | None:
        """Resolve .osu bytes from known beatmapset directories without rescanning Songs/."""
        target_id = str(beatmap_id).encode("ascii")
        target_ver = (version or "").strip().encode("utf-8", errors="ignore")
        fallback_raw: bytes | None = None

        for sdir in set_dirs:
            try:
                with os.scandir(sdir) as it:
                    osu_files = [Path(e.path) for e in it if e.is_file() and e.name.lower().endswith(".osu")]
            except OSError:
                continue
            for fp in osu_files:
                try:
                    raw = fp.read_bytes()
                except OSError:
                    continue
                if not _is_valid_osu(raw):
                    continue
                head = raw[:4096]
                m_id = _BEATMAP_ID_RE.search(head)
                if m_id:
                    if m_id.group(1) == target_id:
                        return raw
                elif target_ver and fallback_raw is None:
                    m_ver = _VERSION_RE.search(head)
                    if m_ver and m_ver.group(1).strip() == target_ver:
                        fallback_raw = raw
        return fallback_raw

    def _find_in_songs(self, set_id: int, beatmap_id: int, version: str, songs_dir: str | Path | None) -> bytes | None:
        if not songs_dir:
            return None
        root = Path(songs_dir)
        if not root.is_dir():
            return None
        prefix = f"{set_id} "
        exact = str(set_id)
        try:
            with os.scandir(root) as it:
                set_dirs = [Path(e.path) for e in it if e.is_dir() and (e.name == exact or e.name.startswith(prefix))]
        except OSError:
            return None
        return self.find_in_set_dirs(set_dirs, beatmap_id, version)

    def _fetch_public_osu(
        self,
        beatmap_id: int,
        stop: threading.Event | None = None,
        balanced: bool = False,
    ) -> bytes | None:
        urls = [
            (f"https://osu.direct/api/osu/{beatmap_id}", LIMITERS.get("osu.direct")),
            (f"https://osu.ppy.sh/osu/{beatmap_id}", LIMITERS.get("osu.ppy.sh.osu")),
        ]
        if not balanced:
            for url, limiter in urls:
                if stop is not None and stop.is_set():
                    return None
                if limiter is not None and not limiter.wait(stop):
                    return None
                try:
                    r = session().get(url, timeout=15)
                except requests.RequestException:
                    continue
                if r.status_code == 429 and limiter is not None:
                    limiter.block_for(retry_after(r, 30))
                    continue
                if r.status_code == 200 and _is_valid_osu(r.content):
                    return r.content
            return None

        import time as _time
        remaining = list(urls)
        while remaining:
            if stop is not None and stop.is_set():
                return None
            chosen_idx = None
            min_delay = 1e9
            for idx, (_u, lim) in enumerate(remaining):
                if lim is None:
                    chosen_idx = idx
                    min_delay = 0.0
                    break
                ok, delay = lim.try_acquire()
                if ok:
                    chosen_idx = idx
                    min_delay = 0.0
                    break
                if delay < min_delay:
                    min_delay = delay
            if chosen_idx is None:
                wait_s = min(max(0.02, min_delay), 0.5)
                if stop is not None:
                    if stop.wait(wait_s):
                        return None
                else:
                    _time.sleep(wait_s)
                continue
            url, limiter = remaining.pop(chosen_idx)
            try:
                r = session().get(url, timeout=15)
            except requests.RequestException:
                continue
            if r.status_code == 429 and limiter is not None:
                limiter.block_for(retry_after(r, 30))
                continue
            if r.status_code == 200 and _is_valid_osu(r.content):
                return r.content
        return None

    def get_osu_bytes(
        self,
        set_id: int,
        beatmap_id: int,
        version: str = "",
        songs_dir: str | Path | None = None,
        *,
        fetch_remote: bool = True,
        save_disk: bool = True,
        stop: threading.Event | None = None,
        balanced: bool = False,
    ) -> bytes | None:
        cached = self._cache_osu_get(beatmap_id)
        if cached is not None:
            return cached

        disk_dir = data_dir() / "osu_cache"
        disk_path = disk_dir / f"{beatmap_id}.osu"
        try:
            if disk_path.is_file():
                raw = disk_path.read_bytes()
                if _is_valid_osu(raw):
                    self._cache_osu_put(beatmap_id, raw)
                    return raw
        except OSError:
            pass

        local = self._find_in_songs(set_id, beatmap_id, version, songs_dir)
        if local is not None:
            self._cache_osu_put(beatmap_id, local)
            return local

        if not fetch_remote:
            return None

        fetched = self._fetch_public_osu(beatmap_id, stop=stop, balanced=balanced)
        if fetched is not None:
            self._cache_osu_put(beatmap_id, fetched)
            if save_disk:
                try:
                    disk_dir.mkdir(parents=True, exist_ok=True)
                    tmp = disk_path.with_suffix(".tmp")
                    tmp.write_bytes(fetched)
                    tmp.replace(disk_path)
                except OSError:
                    pass
            return fetched

        return None

    def calculate_diff(self, raw_bytes: bytes | None, base_diff: dict, mods_list: list[str], mod_bits: int) -> dict:
        bid = int(base_diff.get("id") or 0)
        base_sr = round(float(base_diff.get("sr") or 0), 2)
        base_len = int(base_diff.get("len") or 0)

        def fallback(err: str) -> dict:
            return {
                "id": bid,
                "v": base_diff.get("v", ""),
                "m": int(base_diff.get("m") or 0),
                "base_sr": base_sr,
                "sr": base_sr,
                "base_len": base_len,
                "len": base_len,
                "bpm": None,
                "cs": None,
                "ar": None,
                "od": None,
                "hp": None,
                "max_combo": None,
                "pp": None,
                "style": None,
                "error": err,
            }

        if not raw_bytes:
            return fallback("unavailable")

        try:
            bm = rosu.Beatmap(bytes=raw_bytes)
            if bm.is_suspicious():
                return fallback("suspicious")

            da = rosu.Difficulty(mods=mod_bits, lazer=False).calculate(bm)
            ba = rosu.BeatmapAttributesBuilder(map=bm, mods=mod_bits).build()

            clock = _safe_float(getattr(ba, "clock_rate", 1.0), 1.0)
            if clock <= 0:
                clock = 1.0
            base_bpm = _safe_float(getattr(bm, "bpm", 0.0), 0.0)
            modded_bpm = round(base_bpm * clock) if base_bpm > 0 else None
            modded_len = max(1, int(round(base_len / clock))) if base_len > 0 else 0

            pp_map: dict[str, int] = {}
            for acc in ACCURACIES:
                perf = rosu.Performance(mods=mod_bits, accuracy=acc, lazer=False).calculate(da)
                pp_map[str(acc)] = _safe_int(getattr(perf, "pp", 0), 0)

            mode_int = int(base_diff.get("m") or 0)
            style_obj = None
            if mode_int == 0:
                st_triple = analyze_osu_style(raw_bytes, bm=bm, da=da, ba=ba, mod_bits=mod_bits)
                style_obj = style_dict(st_triple)

            mc = getattr(da, "max_combo", None)
            return {
                "id": bid,
                "v": base_diff.get("v", ""),
                "m": mode_int,
                "base_sr": base_sr,
                "sr": round(_safe_float(getattr(da, "stars", base_sr), base_sr), 2),
                "base_len": base_len,
                "len": modded_len,
                "bpm": modded_bpm,
                "cs": round(_safe_float(getattr(ba, "cs", 0.0)), 1),
                "ar": round(_safe_float(getattr(ba, "ar", 0.0)), 1),
                "od": round(_safe_float(getattr(ba, "od", 0.0)), 1),
                "hp": round(_safe_float(getattr(ba, "hp", 0.0)), 1),
                "max_combo": int(mc) if mc is not None else None,
                "pp": pp_map,
                "style": style_obj,
                "error": "",
            }
        except Exception:
            return fallback("parse_error")

    def calculate_set(self, set_obj: dict, mods=None, songs_dir: str | Path | None = None, diff_ok_fn=None) -> tuple[list[str], list[dict]]:
        norm_mods, mod_bits = normalize_mods(mods)
        mods_key = tuple(norm_mods)
        sid = int(set_obj["id"])
        diffs = list(set_obj.get("diffs") or [])

        def _direct_local_bytes(d: dict) -> bytes | None:
            folder = set_obj.get("folder")
            osu_file = d.get("osu_file")
            if not (songs_dir and folder and osu_file):
                return None
            fp = Path(songs_dir) / str(folder) / str(osu_file)
            try:
                if fp.is_file():
                    raw = fp.read_bytes()
                    if _is_valid_osu(raw):
                        return raw
            except OSError:
                pass
            return None

        def compute_one(d: dict) -> dict:
            bid = int(d.get("id") or 0)
            cache_key = (bid, mods_key)
            cached = self._cache_res_get(cache_key) if bid else None
            if cached is None:
                raw = _direct_local_bytes(d)
                if raw is None and bid:
                    raw = self.get_osu_bytes(sid, bid, d.get("v", ""), songs_dir)
                cached = self.calculate_diff(raw, d, norm_mods, mod_bits)
                if bid and not cached.get("error"):
                    self._cache_res_put(cache_key, cached)
            out = dict(cached)
            if out.get("pp"):
                out["pp"] = dict(out["pp"])
            if out.get("style"):
                out["style"] = dict(out["style"])
            out["p"] = int(d.get("p") or 0)
            out["ok"] = bool(diff_ok_fn(d)) if diff_ok_fn else True
            return out

        if len(diffs) <= 1:
            results = [compute_one(d) for d in diffs]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(diffs))) as ex:
                results = list(ex.map(compute_one, diffs))

        return norm_mods, results
