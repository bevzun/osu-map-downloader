"""Beatmap-set library: data model, metadata cache, enrichment, size estimates and filtering."""
from __future__ import annotations

import gzip
import json
import math
import os
import queue
import re
import threading
import time
from pathlib import Path

import requests

from .beatmap_features import (
    PATTERN_KEYS,
    adjust_bpm_ar_for_mods,
    canonical_mods_str,
    matches_patterns,
    matches_patterns_compact,
)
from .net import LIMITERS, META_URL, MIRRORS, retry_after, session
from .paths import data_dir, resource_dir
from .pp_calc import estimate_sr_for_mods, sr_mods_key
from .style_calc import STYLE_KEYS, StyleCache, analyze_osu_style, classify_player_style, style_dict, style_matches

MODES = {"osu": 0, "taiko": 1, "fruits": 2, "mania": 3}
STATUS_GROUP = {
    "ranked": "ranked", "approved": "ranked",
    "loved": "loved",
    "qualified": "qualified",
    "pending": "pending", "wip": "pending",
    "graveyard": "graveyard",
}
STATUS_BY_INT = {4: "loved", 3: "qualified", 2: "approved", 1: "ranked", 0: "pending", -1: "wip", -2: "graveyard"}

MB = 1024 * 1024
# size ≈ base + per_sec * length (+ video_per_sec * length when the set has a video and video is wanted)
DEFAULT_SIZE_MODEL = {"base": 1.6 * MB, "per_sec": 0.030 * MB, "video_per_sec": 0.110 * MB}


_PATTERN_BIT = {key: (1 << idx) for idx, key in enumerate(PATTERN_KEYS)}


def _patterns_to_mask(wanted: set[str] | None) -> int:
    mask = 0
    if not wanted:
        return 0
    for key in wanted:
        mask |= _PATTERN_BIT.get(key, 0)
    return mask


def _unpack_bae_entry(entry) -> tuple[float, float, int, str] | None:
    """Return (bpm, ar, pattern_mask, mods_str) from either a compact tuple or full BAE dict."""
    if isinstance(entry, tuple) and len(entry) >= 3:
        return (
            float(entry[0] or 0.0),
            float(entry[1] or 0.0),
            int(entry[2] or 0),
            str(entry[3] if len(entry) >= 4 else "NM"),
        )
    if isinstance(entry, dict):
        attrs = entry.get("attributes") or {}
        mask = 0
        for key, bit in _PATTERN_BIT.items():
            if matches_patterns(entry, {key}):
                mask |= bit
        return (
            float(attrs.get("bpm", 0.0) or 0.0),
            float(attrs.get("ar", 0.0) or 0.0),
            mask,
            str(entry.get("mods", "NM") or "NM"),
        )
    return None


def read_json_gz(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def write_json_gz(path: Path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(path)


def norm_status(s) -> str:
    if isinstance(s, int):
        s = STATUS_BY_INT.get(s, "graveyard")
    return str(s or "graveyard").lower()


def normalize_set(js: dict) -> dict:
    """osu! API / osu.direct beatmapset JSON -> compact dict used everywhere in the app."""
    diffs = []
    for b in js.get("beatmaps") or []:
        mode = b.get("mode")
        diffs.append({
            "id": b.get("id"),
            "v": b.get("version", ""),
            "m": MODES.get(mode, b.get("mode_int", 0)) if isinstance(mode, str) else int(mode or 0),
            "sr": round(float(b.get("difficulty_rating") or 0), 2),
            "len": int(b.get("total_length") or 0),
        })
    diffs.sort(key=lambda d: (d["m"], d["sr"]))
    return {
        "id": int(js["id"]),
        "artist": js.get("artist", ""),
        "title": js.get("title", ""),
        "creator": js.get("creator", ""),
        "status": norm_status(js.get("status")),
        "video": bool(js.get("video")),
        "diffs": diffs,
        "full": True,
    }


# ---------------------------------------------------------------- metadata cache
class MetaCache:
    """Full set metadata + measured sizes, shared between all sources. Persisted in %APPDATA%."""

    def __init__(self):
        self.path = data_dir() / "sets_cache.json.gz"
        self.sets: dict[int, dict] = {}
        self.sizes: dict[int, list] = {}  # id -> [size_with_video, size_no_video]
        self.lock = threading.Lock()
        self._save_lock = threading.Lock()
        self.dirty = False
        try:
            js = read_json_gz(self.path)
            self.sets = {int(k): v for k, v in js.get("sets", {}).items()}
            self.sizes = {int(k): v for k, v in js.get("sizes", {}).items()}
        except Exception:
            pass

    def absorb(self, sets: list[dict]):
        """Pre-fill from a bundled list (does not overwrite fresher cached data)."""
        with self.lock:
            for s in sets:
                sid = s["id"]
                if s.get("full") and sid not in self.sets:
                    self.sets[sid] = {k: v for k, v in s.items() if k not in ("plays", "size", "size_nv")}
                    self.sets[sid]["diffs"] = [{k: v for k, v in d.items() if k != "p"} for d in s["diffs"]]
                if (s.get("size") or s.get("size_nv")) and sid not in self.sizes:
                    self.sizes[sid] = [s.get("size"), s.get("size_nv")]

    def put(self, s: dict):
        with self.lock:
            self.sets[s["id"]] = s
            self.dirty = True

    def put_size(self, sid: int, video: int | None, novideo: int | None):
        with self.lock:
            cur = self.sizes.get(sid, [None, None])
            self.sizes[sid] = [video or cur[0], novideo or cur[1]]
            self.dirty = True

    def save(self, force=False):
        with self._save_lock:
            with self.lock:
                if not (self.dirty or force):
                    return
                snap = {"sets": {str(k): v for k, v in self.sets.items()},
                        "sizes": {str(k): v for k, v in self.sizes.items()}}
                self.dirty = False
            write_json_gz(self.path, snap)


def fetch_meta_mirror(sid: int, stop: threading.Event | None = None) -> dict | None | str:
    """Returns normalized set, None if the set does not exist, or 'retry' on temporary failure."""
    lim = LIMITERS["osu.direct"]
    if not lim.wait(stop):
        return "retry"
    try:
        r = session().get(META_URL.format(id=sid), timeout=20)
    except requests.RequestException:
        return "retry"
    if r.status_code == 200:
        try:
            return normalize_set(r.json())
        except Exception:
            return "retry"
    if r.status_code == 404:
        return None
    if r.status_code == 429:
        lim.block_for(retry_after(r, 30))
    return "retry"


def fetch_size(sid: int, video: bool, stop: threading.Event | None = None) -> int | None:
    name, with_v, no_v = MIRRORS[0]
    lim = LIMITERS["osu.direct"]
    if not lim.wait(stop):
        return None
    try:
        r = session().head((with_v if video else no_v).format(id=sid), timeout=20, allow_redirects=True)
    except requests.RequestException:
        return None
    if r.status_code == 429:
        lim.block_for(retry_after(r, 30))
        return None
    if r.status_code == 200:
        try:
            n = int(r.headers.get("Content-Length", "0"))
            return n if n > 1000 else None
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------- library
class Library:
    def __init__(self, cache: MetaCache, style_cache: StyleCache | None = None):
        self.cache = cache
        self.style_cache = style_cache if style_cache is not None else StyleCache(data_dir() / "styles_cache.json.gz")
        self.sets: dict[int, dict] = {}
        self.source: dict = {}
        self.size_model = dict(DEFAULT_SIZE_MODEL)
        self.lock = threading.RLock()
        self.version = 0  # bumps whenever data changes, so the UI knows to refresh
        self.enrich_total = 0
        self.enrich_done = 0
        self.size_done = 0
        self.size_total = 0
        self.style_done = 0
        self.style_total = 0
        self._enrich_stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._by_bid: dict[int, list[dict]] = {}
        self._player_style_cache: tuple[int, dict | None] = (-1, None)
        self.api = None  # OsuApi | None, used as an extra metadata source

    # ---------- loading
    def load_default(self):
        path = resource_dir() / "data" / "default_list.json.gz"
        js = read_json_gz(path) if path.exists() else {"sets": [], "name": ""}
        if js.get("size_model"):
            self.size_model.update(js["size_model"])
        self.cache.absorb(js["sets"])
        self.style_cache.absorb(js["sets"])
        self._set_data({s["id"]: s for s in js["sets"]},
                       {"kind": "default", "name": js.get("name", ""), "generated": js.get("generated", "")})

    def load_player(self, user: dict, entries: list[dict]):
        sets: dict[int, dict] = {}
        for e in entries:
            b, s = e.get("beatmap") or {}, e.get("beatmapset") or {}
            sid = int(b.get("beatmapset_id") or s.get("id") or 0)
            if not sid:
                continue
            cur = sets.get(sid)
            if cur is None:
                cur = sets[sid] = {
                    "id": sid, "artist": s.get("artist", ""), "title": s.get("title", ""),
                    "creator": s.get("creator", ""), "status": norm_status(s.get("status") or b.get("status")),
                    "video": bool(s.get("video")), "plays": 0, "diffs": [], "full": False,
                }
            cnt = int(e.get("count") or 0)
            cur["plays"] += cnt
            mode = b.get("mode")
            cur["diffs"].append({"id": b.get("id"), "v": b.get("version", ""),
                                 "m": MODES.get(mode, 0) if isinstance(mode, str) else int(mode or 0),
                                 "sr": round(float(b.get("difficulty_rating") or 0), 2),
                                 "len": int(b.get("total_length") or 0), "p": cnt})
        self._set_data(sets, {"kind": "player", "name": user.get("username", ""), "user_id": user.get("id"),
                              "avatar": user.get("avatar_url", ""), "country": (user.get("country") or {}).get("code", "")})

    def _rebuild_bid_index(self):
        idx: dict[int, list[dict]] = {}
        for s in self.sets.values():
            for d in s.get("diffs") or []:
                bid = d.get("id")
                if bid:
                    idx.setdefault(int(bid), []).append(d)
        self._by_bid = idx

    def _set_data(self, sets: dict[int, dict], source: dict):
        self.stop_background()
        with self.lock:
            for s in sets.values():
                self._merge_meta(s)
            self.sets = sets
            self.source = source
            self._rebuild_bid_index()
            self.version += 1
        self.start_enrich()

    def _merge_meta(self, s: dict):
        meta = self.cache.sets.get(s["id"])
        replaced = False
        if meta and not s.get("full"):
            played = {d["id"]: d.get("p", 0) for d in s["diffs"]}
            existing_st = {d["id"]: d.get("st") for d in s["diffs"] if d.get("st")}
            merged_diffs = []
            for d in meta["diffs"]:
                nd = dict(d, p=played.get(d["id"], 0))
                if not nd.get("st") and d.get("id") in existing_st:
                    nd["st"] = existing_st[d["id"]]
                merged_diffs.append(nd)
            s["diffs"] = merged_diffs
            replaced = True
            for k in ("artist", "title", "creator", "status", "video"):
                s[k] = meta.get(k, s.get(k))
            s["full"] = True
            s.pop("_hay", None)
        for d in s.get("diffs") or []:
            if d.get("m") == 0 and d.get("id") and not d.get("st"):
                st = self.style_cache.get(d["id"])
                if st is not None:
                    d["st"] = st
        if replaced and self._by_bid is not None:
            for d in s.get("diffs") or []:
                bid = d.get("id")
                if bid:
                    lst = self._by_bid.setdefault(int(bid), [])
                    if d not in lst:
                        lst.append(d)
        sz = self.cache.sizes.get(s["id"])
        if sz:
            s["size"], s["size_nv"] = sz[0], sz[1]

    def put_style(self, beatmap_id: int, triple: list[int] | tuple[int, int, int], save: bool = False, bump_version: bool = True):
        sd = style_dict(triple)
        if sd is None:
            return
        norm = [sd["aim"], sd["stream"], sd["tech"]]
        bid = int(beatmap_id)
        self.style_cache.put(bid, norm)
        changed = False
        with self.lock:
            for d in self._by_bid.get(bid, ()):
                if d.get("st") != norm:
                    d["st"] = list(norm)
                    changed = True
            if changed and bump_version:
                self.version += 1
        if save:
            self.style_cache.save()

    def player_style(self) -> dict | None:
        """Aggregate playstyle breakdown across analyzed osu!standard maps in the loaded profile."""
        with self.lock:
            if self._player_style_cache[0] == self.version:
                return self._player_style_cache[1]
            has_diff_plays = any(
                d.get("p", 0) > 0
                for s in self.sets.values()
                for d in s.get("diffs") or []
            )
            samples: list[tuple[list[int], float]] = []
            total_count = 0
            if has_diff_plays:
                for s in self.sets.values():
                    for d in s.get("diffs") or []:
                        if d.get("m") == 0 and d.get("p", 0) > 0:
                            total_count += 1
                            st = d.get("st")
                            if st:
                                samples.append((st, math.log1p(d["p"])))
            else:
                for s in self.sets.values():
                    diffs = s.get("diffs") or []
                    if any(d.get("m") == 0 for d in diffs):
                        total_count += 1
                        rep = self._rep_style(diffs)
                        if rep:
                            samples.append((rep, math.log1p(max(1, s.get("plays", 1)))))
            res = classify_player_style(samples, total_count)
            self._player_style_cache = (self.version, res)
            return res

    # ---------- background enrichment (all difficulties of each set)
    def stop_background(self):
        self._enrich_stop.set()
        for t in self._threads:
            t.join(timeout=3)
        self._threads = []
        self._enrich_stop = threading.Event()

    def start_enrich(self):
        with self.lock:
            missing = [sid for sid, s in self.sets.items() if not s.get("full")]
        self.enrich_total, self.enrich_done = len(missing), 0
        if not missing:
            return
        q: queue.Queue[int] = queue.Queue()
        for sid in missing:
            q.put(sid)
        stop = self._enrich_stop

        def worker(use_api: bool):
            while not stop.is_set():
                try:
                    sid = q.get_nowait()
                except queue.Empty:
                    return
                res = None
                for attempt in range(3):
                    if stop.is_set():
                        return
                    if use_api and self.api is not None:
                        try:
                            js = self.api.beatmapset(sid, stop)
                            res = normalize_set(js) if js else None
                        except Exception:
                            res = "retry"
                    else:
                        res = fetch_meta_mirror(sid, stop)
                    if res != "retry":
                        break
                    stop.wait(2 + attempt * 3)
                if isinstance(res, dict):
                    self.cache.put(res)
                    with self.lock:
                        s = self.sets.get(sid)
                        if s is not None:
                            self._merge_meta(s)
                            self.version += 1
                with self.lock:
                    self.enrich_done += 1
                if self.enrich_done % 100 == 0:
                    self.cache.save()
            self.cache.save()

        n_mirror = 3
        for i in range(n_mirror):
            self._threads.append(threading.Thread(target=worker, args=(False,), daemon=True))
        if self.api is not None:
            self._threads.append(threading.Thread(target=worker, args=(True,), daemon=True))
        for t in self._threads:
            t.start()

    def refine_sizes(self, ids: list[int], video: bool, stop: threading.Event):
        """Measure exact download sizes (HEAD requests) for the given sets. Runs until done or stopped."""
        todo = []
        with self.lock:
            for sid in ids:
                s = self.sets.get(sid)
                if s is None:
                    continue
                want_v = video and s.get("video")
                if (s.get("size") if want_v else (s.get("size_nv") or (not s.get("video") and s.get("size")))) is None:
                    todo.append((sid, bool(want_v)))
        self.size_total, self.size_done = len(todo), 0
        for sid, want_v in todo:
            if stop.is_set():
                break
            n = fetch_size(sid, want_v, stop)
            if n:
                with self.lock:
                    s = self.sets.get(sid)
                    if want_v:
                        self.cache.put_size(sid, n, None)
                    elif s is not None and not s.get("video"):
                        self.cache.put_size(sid, n, n)  # no video in set: both variants are equal
                    else:
                        self.cache.put_size(sid, None, n)
                    if s is not None:
                        sz = self.cache.sizes[sid]
                        s["size"], s["size_nv"] = sz[0], sz[1]
                    self.version += 1
            self.size_done += 1
        self.cache.save()

    # ---------- sizes
    def set_size(self, s: dict, video: bool) -> tuple[int, bool]:
        """(bytes, exact?) for downloading this set with/without video."""
        has_v = bool(s.get("video"))
        if video and has_v:
            if s.get("size"):
                return s["size"], True
        else:
            if s.get("size_nv"):
                return s["size_nv"], True
            if not has_v and s.get("size"):
                return s["size"], True
        m = self.size_model
        length = max((d["len"] for d in s["diffs"]), default=120)
        est = m["base"] + m["per_sec"] * length
        if video and has_v:
            est += m["video_per_sec"] * length
        return int(est), False

    # ---------- filtering
    @staticmethod
    def _effective_sr_len(
        d: dict,
        f: dict,
        mod_sr_map: dict[int, float] | None = None,
    ) -> tuple[float, bool, int]:
        mods_str = f.get("mods", "NM")
        sr_key, _ = sr_mods_key(mods_str)
        clock = 1.5 if "DT" in mods_str else (0.75 if "HT" in mods_str else 1.0)
        base_sr = float(d.get("sr") or 0.0)
        base_len = int(d.get("len") or 0)
        eff_len = max(1, int(round(base_len / clock))) if (clock != 1.0 and base_len > 0) else base_len
        if sr_key == "NM":
            return base_sr, True, eff_len
        bid = int(d.get("id") or 0)
        if mod_sr_map and bid and bid in mod_sr_map:
            return float(mod_sr_map[bid]), True, eff_len
        return estimate_sr_for_mods(base_sr, sr_key), False, eff_len

    @classmethod
    def _diff_non_bae_ok(
        cls,
        d: dict,
        f: dict,
        mod_sr_map: dict[int, float] | None = None,
    ) -> bool:
        if d["m"] not in f["modes"]:
            return False
        eff_sr, _, eff_len = cls._effective_sr_len(d, f, mod_sr_map)
        lo, hi = f["sr"]
        if eff_sr < lo or (hi is not None and eff_sr > hi):
            return False
        lo, hi = f["len"]
        if eff_len < lo or (hi is not None and eff_len > hi):
            return False
        return True

    @classmethod
    def _diff_bae_attrs_ok(
        cls,
        d: dict,
        f: dict,
        bae_lookup: dict[int, dict | tuple] | None = None,
    ) -> bool:
        bpm_lo, bpm_hi = f.get("bpm") or (None, None)
        ar_lo, ar_hi = f.get("ar") or (None, None)
        if bpm_lo is None and bpm_hi is None and ar_lo is None and ar_hi is None:
            return True
        if d["m"] != 0:
            return False
        bid = int(d.get("id") or 0)
        mods_str = f.get("mods", "NM")
        raw_rec = bae_lookup.get(bid) if (bae_lookup and bid) else None
        if raw_rec is not None:
            if isinstance(raw_rec, tuple) and len(raw_rec) >= 3:
                bpm_val = float(raw_rec[0] or 0.0)
                ar_val = float(raw_rec[1] or 0.0)
                rec_mods = str(raw_rec[3] if len(raw_rec) >= 4 else "NM")
            else:
                attrs = raw_rec.get("attributes") or {}
                bpm_val = float(attrs.get("bpm", 0.0) or 0.0)
                ar_val = float(attrs.get("ar", 0.0) or 0.0)
                rec_mods = str(raw_rec.get("mods", "NM") or "NM")
            if rec_mods != mods_str:
                bpm_val, ar_val = adjust_bpm_ar_for_mods(bpm_val, ar_val, mods_str)
        elif isinstance(d.get("bf"), (list, tuple)) and len(d["bf"]) >= 3:
            bpm_val, ar_val = adjust_bpm_ar_for_mods(float(d["bf"][0] or 0.0), float(d["bf"][1] or 0.0), mods_str)
        else:
            return False
        if bpm_lo is not None and bpm_val < bpm_lo:
            return False
        if bpm_hi is not None and bpm_val > bpm_hi:
            return False
        if ar_lo is not None and ar_val < ar_lo:
            return False
        if ar_hi is not None and ar_val > ar_hi:
            return False
        return True

    @classmethod
    def _diff_base_ok(
        cls,
        d: dict,
        f: dict,
        bae_lookup: dict[int, dict | tuple] | None = None,
        mod_sr_map: dict[int, float] | None = None,
    ) -> bool:
        return cls._diff_non_bae_ok(d, f, mod_sr_map=mod_sr_map) and cls._diff_bae_attrs_ok(d, f, bae_lookup=bae_lookup)

    @classmethod
    def _diff_style_pat_ok(
        cls,
        d: dict,
        f: dict,
        bae_lookup: dict[int, dict | tuple] | None = None,
        pat_mask: int | None = None,
    ) -> bool:
        if f["styles"]:
            if d["m"] != 0:
                return False
            if not style_matches(d.get("st"), f["styles"], f["style_min"]):
                return False
        if f.get("patterns"):
            if d["m"] != 0:
                return False
            bid = int(d.get("id") or 0)
            raw_rec = bae_lookup.get(bid) if (bae_lookup and bid) else None
            if raw_rec is not None:
                if isinstance(raw_rec, tuple) and len(raw_rec) >= 3:
                    mask = pat_mask if pat_mask is not None else _patterns_to_mask(f["patterns"])
                    if not (int(raw_rec[2]) & mask):
                        return False
                elif not matches_patterns(raw_rec, f["patterns"]):
                    return False
            elif isinstance(d.get("bf"), (list, tuple)) and len(d["bf"]) >= 3:
                mask = pat_mask if pat_mask is not None else _patterns_to_mask(f["patterns"])
                if not (int(d["bf"][2]) & mask):
                    return False
            else:
                return False
        return True

    @classmethod
    def _diff_ok(
        cls,
        d: dict,
        f: dict,
        bae_lookup: dict[int, dict | tuple] | None = None,
        mod_sr_map: dict[int, float] | None = None,
    ) -> bool:
        return cls._diff_base_ok(d, f, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map) and cls._diff_style_pat_ok(
            d, f, bae_lookup=bae_lookup
        )

    @staticmethod
    def _candidate_diffs(s: dict, f: dict) -> list[dict]:
        diffs = s["diffs"]
        if f["played_only"] and any(d.get("p", 0) > 0 for d in diffs):
            return [d for d in diffs if d.get("p", 0) > 0]
        return diffs

    def base_matching_diffs(
        self,
        s: dict,
        f: dict,
        bae_lookup: dict[int, dict] | None = None,
        mod_sr_map: dict[int, float] | None = None,
    ) -> list[dict]:
        return [d for d in self._candidate_diffs(s, f) if self._diff_base_ok(d, f, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map)]

    def matching_diffs(
        self,
        s: dict,
        f: dict,
        bae_lookup: dict[int, dict] | None = None,
        mod_sr_map: dict[int, float] | None = None,
    ) -> list[dict]:
        return [d for d in self._candidate_diffs(s, f) if self._diff_ok(d, f, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map)]

    def _set_meta_ok(self, s: dict, f: dict) -> bool:
        if STATUS_GROUP.get(s["status"], "graveyard") not in f["statuses"]:
            return False
        if s.get("plays", 0) < f["min_plays"]:
            return False
        if f["search"]:
            hay = s.get("_hay")
            if hay is None:
                hay = f"{s['artist']} {s['title']} {s['creator']} {s['id']}".lower()
                s["_hay"] = hay
            if not all(w in hay for w in f["search"]):
                return False
        return True

    def matches_base(
        self,
        s: dict,
        f: dict,
        bae_lookup: dict[int, dict] | None = None,
        mod_sr_map: dict[int, float] | None = None,
    ) -> bool:
        return self._set_meta_ok(s, f) and bool(self.base_matching_diffs(s, f, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map))

    def matches(
        self,
        s: dict,
        f: dict,
        bae_lookup: dict[int, dict] | None = None,
        mod_sr_map: dict[int, float] | None = None,
    ) -> bool:
        return self._set_meta_ok(s, f) and bool(self.matching_diffs(s, f, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map))

    @staticmethod
    def _rep_style(diffs: list[dict]) -> list[int] | None:
        osu_styled = [d for d in diffs if d.get("m") == 0 and d.get("st")]
        if not osu_styled:
            return None
        best = max(osu_styled, key=lambda d: (d.get("p", 0) > 0, d.get("p", 0), d.get("sr", 0)))
        return best.get("st")

    @staticmethod
    def _best_style_val(diffs: list[dict], idx: int) -> int:
        best = -1
        for d in diffs:
            if d.get("m") == 0:
                st = d.get("st")
                if isinstance(st, (list, tuple)) and len(st) == 3:
                    v = int(st[idx])
                    if v > best:
                        best = v
        return best

    @staticmethod
    def _sort_key_fn(sort: str, diffs_fn, f: dict | None = None, mod_sr_map: dict[int, float] | None = None):
        def _sr(d: dict) -> float:
            return Library._effective_sr_len(d, f, mod_sr_map)[0] if f is not None else float(d.get("sr") or 0)

        def _len(d: dict) -> int:
            return Library._effective_sr_len(d, f, mod_sr_map)[2] if f is not None else int(d.get("len") or 0)

        return {
            "plays": lambda s: (-s.get("plays", 0), -s.get("last_played", 0), s["id"]),
            "stars_desc": lambda s: -max((_sr(d) for d in diffs_fn(s)), default=0),
            "stars_asc": lambda s: min((_sr(d) for d in diffs_fn(s)), default=99),
            "length": lambda s: -max((_len(d) for d in diffs_fn(s)), default=0),
            "newest": lambda s: -s["id"],
            "artist": lambda s: (s["artist"].lower(), s["title"].lower()),
            "aim_desc": lambda s: (0 if Library._best_style_val(diffs_fn(s), 0) >= 0 else 1, -Library._best_style_val(diffs_fn(s), 0), -s.get("plays", 0), s["id"]),
            "stream_desc": lambda s: (0 if Library._best_style_val(diffs_fn(s), 1) >= 0 else 1, -Library._best_style_val(diffs_fn(s), 1), -s.get("plays", 0), s["id"]),
            "tech_desc": lambda s: (0 if Library._best_style_val(diffs_fn(s), 2) >= 0 else 1, -Library._best_style_val(diffs_fn(s), 2), -s.get("plays", 0), s["id"]),
        }.get(sort, lambda s: (-s.get("plays", 0), s["id"]))

    @staticmethod
    def parse_filters(raw: dict) -> dict:
        raw = raw or {}

        def sr_rng(v):
            v = list(v) if v else [0, None]
            lo, hi = (v + [None, None])[:2]
            lo = max(0.0, float(lo or 0))
            if hi is None or str(hi).strip() == "":
                hi_val = None
            else:
                hf = float(hi)
                hi_val = None if hf == 10.0 else hf
            if hi_val is not None and lo > hi_val:
                lo, hi_val = hi_val, lo
            return [lo, hi_val]

        def len_rng(v, exact=False):
            v = list(v) if v else [0, None]
            lo, hi = (v + [None, None])[:2]
            lo = max(0.0, float(lo or 0))
            if hi is None or str(hi).strip() == "":
                hi_val = None
            else:
                hf = max(0.0, float(hi))
                if not exact and hf == 600.0 and (lo == 0.0 or lo == 600.0):
                    hi_val = None
                else:
                    hi_val = hf
            if hi_val is not None and lo > hi_val:
                lo, hi_val = hi_val, lo
            return [lo, hi_val]

        def opt_rng(v):
            if not v or not isinstance(v, (list, tuple)):
                return [None, None]
            lo_raw, hi_raw = (list(v) + [None, None])[:2]
            lo_val = None
            hi_val = None
            try:
                if lo_raw not in (None, ""):
                    lo_val = float(lo_raw)
            except (TypeError, ValueError):
                lo_val = None
            try:
                if hi_raw not in (None, ""):
                    hi_val = float(hi_raw)
            except (TypeError, ValueError):
                hi_val = None
            return [lo_val, hi_val]

        styles = {str(x).lower() for x in (raw.get("styles") or []) if str(x).lower() in STYLE_KEYS}
        patterns = {str(x).lower() for x in (raw.get("patterns") or []) if str(x).lower() in PATTERN_KEYS}
        try:
            style_min = int(raw.get("style_min") or 45)
        except (TypeError, ValueError):
            style_min = 45
        style_min = max(20, min(90, style_min))
        mods_str = canonical_mods_str(raw.get("mods"))[0]
        raw_view = str(raw.get("view") or "all").lower()
        view = raw_view if raw_view in ("todo", "have", "all") else "all"

        return {
            "modes": set(int(m) for m in raw.get("modes", [0, 1, 2, 3])),
            "statuses": set(raw.get("statuses", ["ranked", "loved", "qualified", "pending", "graveyard"])),
            "sr": sr_rng(raw.get("sr")),
            "len": len_rng(raw.get("len"), exact=bool(raw.get("len_exact"))),
            "bpm": opt_rng(raw.get("bpm")),
            "ar": opt_rng(raw.get("ar")),
            "patterns": patterns,
            "mods": mods_str,
            "min_plays": int(raw.get("min_plays") or 0),
            "search": [w for w in str(raw.get("search") or "").lower().split() if w],
            "video": bool(raw.get("video", True)),
            "skip_have": True,
            "view": view,
            "played_only": bool(raw.get("played_only", True)),
            "styles": styles,
            "style_min": style_min,
        }

    def select(
        self,
        raw: dict,
        have: set[int],
        blocked: set[int],
        bae_lookup: dict[int, dict] | None = None,
        mod_sr_map: dict[int, float] | None = None,
    ) -> tuple[list[dict], int, dict]:
        """Sets to download (most played first), estimated total bytes, parsed filters."""
        f = self.parse_filters(raw)
        with self.lock:
            todo = [s for s in self.sets.values() if self.matches(s, f, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map)
                    and s["id"] not in blocked and not (f["skip_have"] and s["id"] in have)]
            todo.sort(key=lambda s: (-s.get("plays", 0), s["id"]))
            total = sum(self.set_size(s, f["video"])[0] for s in todo)

            def _pick_bid(s: dict) -> int:
                diffs = [d for d in (s.get("diffs") or []) if int(d.get("id") or 0) > 0]
                if not diffs:
                    return 0
                best = max(diffs, key=lambda d: (int(d.get("p") or 0), float(d.get("sr") or 0)))
                return int(best.get("id") or 0)

            return [{"id": s["id"], "bid": _pick_bid(s), "title": f"{s['artist']} - {s['title']}"} for s in todo], total, f

    def collection_specs(
        self,
        raw: dict,
        set_ids: set[int] | None = None,
        bae_lookup: dict[int, dict] | None = None,
        mod_sr_map: dict[int, float] | None = None,
    ) -> dict[int, dict]:
        """Return {set_id: {'ids': set[int], 'versions': set[str]}} for matching/played diffs."""
        f = self.parse_filters(raw)
        out: dict[int, dict] = {}
        with self.lock:
            for sid, s in self.sets.items():
                if set_ids is not None:
                    if sid not in set_ids:
                        continue
                elif not self.matches(s, f, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map):
                    continue
                diffs = self.matching_diffs(s, f, bae_lookup=bae_lookup, mod_sr_map=mod_sr_map) or self._candidate_diffs(s, f)
                out[sid] = {
                    "ids": {int(d["id"]) for d in diffs if d.get("id")},
                    "versions": {str(d["v"]).strip().lower() for d in diffs if d.get("v")},
                }
        return out

    def _filter_sets(
        self,
        f: dict,
        have: set[int],
        blocked: set[int],
        bae_lookup: dict[int, dict | tuple] | None = None,
        bae_analyzed_ids: set[int] | None = None,
        mod_sr_map: dict[int, float] | None = None,
        cancel_check=None,
        only_ids: set[int] | None = None,
        collect_cov: bool = True,
    ) -> dict | None:
        has_bpm_ar = (
            f["bpm"][0] is not None or f["bpm"][1] is not None
            or f["ar"][0] is not None or f["ar"][1] is not None
        )
        bae_filter_active = bool(f["patterns"] or has_bpm_ar)
        has_style_or_pat = bool(f["styles"] or f["patterns"])
        pat_mask = _patterns_to_mask(f["patterns"])
        known_bae = bae_analyzed_ids if bae_analyzed_ids is not None else (set(bae_lookup) if bae_lookup else set())

        def _diff_has_bae(d: dict) -> bool:
            bid = d.get("id")
            if not bid:
                return False
            if int(bid) in known_bae:
                return True
            return isinstance(d.get("bf"), (list, tuple)) and len(d["bf"]) >= 3

        matched: list[dict] = []
        matched_diffs_by_sid: dict[int, list[dict]] = {}
        style_eligible = 0
        style_analyzed = 0
        style_unanalyzed_diffs = 0
        bae_eligible = 0
        bae_analyzed = 0
        bae_unanalyzed_diffs = 0
        bae_todo_unanalyzed_sets = 0
        bae_todo_unanalyzed_diffs = 0

        for idx, s in enumerate(self.sets.values()):
            if cancel_check is not None and (idx & 127) == 0 and cancel_check():
                return None
            sid = s["id"]
            if only_ids is not None and sid not in only_ids:
                continue
            if not self._set_meta_ok(s, f):
                continue
            cand = self._candidate_diffs(s, f)
            non_bae_diffs = [d for d in cand if self._diff_non_bae_ok(d, f, mod_sr_map=mod_sr_map)]
            if not non_bae_diffs:
                continue

            if collect_cov:
                osu_cov = [d for d in non_bae_diffs if d["m"] == 0]
                if osu_cov:
                    bae_eligible += 1
                    any_bae = False
                    unan = 0
                    for d in osu_cov:
                        if _diff_has_bae(d):
                            any_bae = True
                        elif d.get("id"):
                            unan += 1
                    if any_bae:
                        bae_analyzed += 1
                    bae_unanalyzed_diffs += unan
                    if unan > 0 and (sid not in blocked) and not (f["skip_have"] and sid in have):
                        bae_todo_unanalyzed_sets += 1
                        bae_todo_unanalyzed_diffs += unan

            if has_bpm_ar:
                base_diffs = [d for d in non_bae_diffs if self._diff_bae_attrs_ok(d, f, bae_lookup=bae_lookup)]
                if not base_diffs:
                    continue
            else:
                base_diffs = non_bae_diffs

            if collect_cov:
                osu_base = [d for d in base_diffs if d["m"] == 0]
                if osu_base:
                    style_eligible += 1
                    if any(d.get("st") for d in osu_base):
                        style_analyzed += 1
                    style_unanalyzed_diffs += sum(1 for d in osu_base if not d.get("st") and d.get("id"))

            if has_style_or_pat:
                match_diffs = [
                    d for d in base_diffs
                    if self._diff_style_pat_ok(d, f, bae_lookup=bae_lookup, pat_mask=pat_mask)
                ]
                if not match_diffs:
                    continue
            else:
                match_diffs = base_diffs

            matched.append(s)
            matched_diffs_by_sid[sid] = match_diffs

        if cancel_check is not None and cancel_check():
            return None

        return {
            "matched": matched,
            "matched_diffs_by_sid": matched_diffs_by_sid,
            "bae_filter_active": bae_filter_active,
            "style_eligible": style_eligible,
            "style_analyzed": style_analyzed,
            "style_unanalyzed_diffs": style_unanalyzed_diffs,
            "bae_eligible": bae_eligible,
            "bae_analyzed": bae_analyzed,
            "bae_unanalyzed_diffs": bae_unanalyzed_diffs,
            "bae_todo_unanalyzed_sets": bae_todo_unanalyzed_sets,
            "bae_todo_unanalyzed_diffs": bae_todo_unanalyzed_diffs,
        }

    def count_matches(
        self,
        raw: dict,
        have: set[int],
        blocked: set[int] = frozenset(),
        bae_lookup: dict[int, dict | tuple] | None = None,
        mod_sr_map: dict[int, float] | None = None,
        cancel_check=None,
        only_ids: set[int] | None = None,
    ) -> dict | None:
        """Compute matched/have/blocked/todo counts and sizes without sorting or building items."""
        f = self.parse_filters(raw)
        with self.lock:
            res = self._filter_sets(
                f,
                have,
                blocked,
                bae_lookup=bae_lookup,
                mod_sr_map=mod_sr_map,
                cancel_check=cancel_check,
                only_ids=only_ids,
                collect_cov=False,
            )
            if res is None:
                return None
            matched = res["matched"]
            have_n = sum(1 for s in matched if s["id"] in have)
            blocked_n = sum(1 for s in matched if s["id"] in blocked and s["id"] not in have)
            todo = [s for s in matched if s["id"] not in blocked and s["id"] not in have]
            size, exact = 0, 0
            for s in todo:
                n, ex = self.set_size(s, f["video"])
                size += n
                exact += ex
            return {
                "matched": len(matched),
                "have": have_n,
                "blocked": blocked_n,
                "count": len(todo),
                "size": size,
                "size_exact": exact,
            }

    def query(self, raw: dict, have: set[int], blocked: set[int] = frozenset(), sort: str = "plays",
              offset: int = 0, limit: int = 100, bae_lookup: dict[int, dict | tuple] | None = None,
              bae_analyzed_ids: set[int] | None = None, resolve_mod_sr=None,
              mod_sr_map: dict[int, float] | None = None, cancel_check=None,
              only_ids: set[int] | None = None) -> dict:
        f = self.parse_filters(raw)
        with self.lock:
            filt = self._filter_sets(
                f,
                have,
                blocked,
                bae_lookup=bae_lookup,
                bae_analyzed_ids=bae_analyzed_ids,
                mod_sr_map=mod_sr_map,
                cancel_check=cancel_check,
                only_ids=only_ids,
                collect_cov=True,
            )
            if filt is None:
                return {"stale": True, "version": self.version}

            matched = filt["matched"]
            matched_diffs_by_sid = filt["matched_diffs_by_sid"]
            bae_filter_active = filt["bae_filter_active"]
            style_eligible = filt["style_eligible"]
            style_analyzed = filt["style_analyzed"]
            style_unanalyzed_diffs = filt["style_unanalyzed_diffs"]
            bae_eligible = filt["bae_eligible"]
            bae_analyzed = filt["bae_analyzed"]
            bae_unanalyzed_diffs = filt["bae_unanalyzed_diffs"]
            bae_todo_unanalyzed_sets = filt["bae_todo_unanalyzed_sets"]
            bae_todo_unanalyzed_diffs = filt["bae_todo_unanalyzed_diffs"]

            have_list = [s for s in matched if s["id"] in have]
            have_n = len(have_list)
            blocked_n = sum(1 for s in matched if s["id"] in blocked and s["id"] not in have)
            todo = [s for s in matched if s["id"] not in blocked and s["id"] not in have]
            size, exact = 0, 0
            for s in todo:
                n, ex = self.set_size(s, f["video"])
                size += n
                exact += ex

            def md(s):
                return matched_diffs_by_sid.get(s["id"]) or self._candidate_diffs(s, f)

            keyf = self._sort_key_fn(sort, md, f=f, mod_sr_map=mod_sr_map)
            view = f["view"]
            pool = todo if view == "todo" else (have_list if view == "have" else matched)
            shown = sorted(pool, key=keyf)[offset:offset + limit]
            if cancel_check is not None and cancel_check():
                return {"stale": True, "version": self.version}
            sr_key, _ = sr_mods_key(f["mods"])
            shown_vis = [matched_diffs_by_sid[s["id"]] for s in shown]
            effective_sr_map = mod_sr_map if mod_sr_map is not None else {}
            if mod_sr_map is None and sr_key != "NM" and resolve_mod_sr is not None:
                shown_bids = [int(d["id"]) for vis in shown_vis for d in vis if d.get("id")]
                if shown_bids:
                    effective_sr_map = resolve_mod_sr(shown_bids, sr_key) or {}
            items = []
            for s, vis in zip(shown, shown_vis):
                n, ex = self.set_size(s, f["video"])
                diff_items = []
                for d in vis:
                    eff_sr, sr_exact, eff_len = self._effective_sr_len(d, f, effective_sr_map)
                    diff_items.append({
                        "id": d.get("id"),
                        "v": d["v"],
                        "m": d["m"],
                        "sr": eff_sr,
                        "base_sr": d["sr"],
                        "sr_exact": sr_exact,
                        "len": eff_len,
                        "base_len": d["len"],
                        "p": d.get("p", 0),
                        "st": d.get("st"),
                        "ok": True,
                    })
                items.append({
                    "id": s["id"], "artist": s["artist"], "title": s["title"], "creator": s["creator"],
                    "status": s["status"], "video": s.get("video", False), "plays": s.get("plays", 0),
                    "have": s["id"] in have, "blocked": s["id"] in blocked, "size": n, "size_exact": ex, "full": s.get("full", False),
                    "total_diffs": len(s["diffs"]),
                    "style": style_dict(self._rep_style(vis)),
                    "diffs": diff_items,
                })
            return {
                "version": self.version,
                "total_sets": len(self.sets),
                "matched": len(matched),
                "have": have_n,
                "blocked": blocked_n,
                "count": len(todo),
                "view": view,
                "view_total": len(pool),
                "size": size,
                "size_exact": exact,
                "style_eligible": style_eligible,
                "style_analyzed": style_analyzed,
                "style_unanalyzed_diffs": style_unanalyzed_diffs,
                "bae_eligible": bae_eligible,
                "bae_analyzed": bae_analyzed,
                "bae_unanalyzed_diffs": bae_unanalyzed_diffs,
                "bae_todo_unanalyzed_sets": bae_todo_unanalyzed_sets,
                "bae_todo_unanalyzed_diffs": bae_todo_unanalyzed_diffs,
                "bae_filter_active": bae_filter_active,
                "items": items,
                "offset": offset,
            }

    # ---------- style scanning & background analysis
    def start_local_style_scan(self, pp, songs_dir: str | None, yield_fn=None):
        """Scan local Songs/ and osu_cache/ in background to populate styles without network requests."""
        with self.lock:
            todo = []
            for sid, s in self.sets.items():
                for d in s.get("diffs") or []:
                    if d.get("m") == 0 and d.get("id") and not d.get("st"):
                        todo.append((sid, int(d["id"]), d.get("v", "")))
        if not todo:
            return
        stop = self._enrich_stop

        def worker():
            set_dirs_by_id: dict[int, list[Path]] = {}
            if songs_dir:
                root = Path(songs_dir)
                if root.is_dir():
                    rx = re.compile(r"^(\d+)(?:\s|$)")
                    try:
                        with os.scandir(root) as it:
                            for e in it:
                                if e.is_dir():
                                    m = rx.match(e.name)
                                    if m:
                                        set_dirs_by_id.setdefault(int(m.group(1)), []).append(Path(e.path))
                    except OSError:
                        pass

            updated = 0
            for sid, bid, ver in todo:
                if stop.is_set():
                    break
                if yield_fn is not None:
                    yield_fn()
                raw = pp.get_osu_bytes(sid, bid, ver, None, fetch_remote=False)
                if raw is None and sid in set_dirs_by_id:
                    raw = pp.find_in_set_dirs(set_dirs_by_id[sid], bid, ver)
                    if raw is not None:
                        pp._cache_osu_put(bid, raw)
                if raw is None:
                    continue
                triple = analyze_osu_style(raw)
                if triple is not None:
                    self.put_style(bid, triple, save=False, bump_version=False)
                    updated += 1
                    if updated % 25 == 0:
                        with self.lock:
                            self.version += 1
            if updated:
                self.style_cache.save()
                with self.lock:
                    self.version += 1

        t = threading.Thread(target=worker, daemon=True)
        self._threads.append(t)
        t.start()

    def collect_style_todo(self, raw: dict, sort: str = "plays") -> list[tuple[int, int, str]]:
        """Collect (set_id, beatmap_id, version) for base-matching osu! diffs lacking style."""
        f = self.parse_filters(raw)
        with self.lock:
            base_matched = [s for s in self.sets.values() if self.matches_base(s, f)]

            def md(s):
                return self.base_matching_diffs(s, f) or self._candidate_diffs(s, f)

            ordered = sorted(base_matched, key=self._sort_key_fn(sort, md))
            todo: list[tuple[int, int, str]] = []
            seen: set[int] = set()
            for s in ordered:
                sid = int(s["id"])
                for d in self.base_matching_diffs(s, f):
                    bid = d.get("id")
                    if d.get("m") == 0 and bid and not d.get("st") and int(bid) not in seen:
                        seen.add(int(bid))
                        todo.append((sid, int(bid), d.get("v", "")))
            return todo

    def analyze_styles_items(self, todo: list[tuple[int, int, str]], pp, songs_dir: str | None, stop: threading.Event, on_raw=None):
        """Fetch .osu files (without bloating disk osu_cache) and compute styles for todo items."""
        self.style_total = len(todo)
        self.style_done = 0
        if not todo:
            return
        q: queue.Queue[tuple[int, int, str]] = queue.Queue()
        for item in todo:
            q.put(item)

        def worker():
            while not stop.is_set():
                try:
                    sid, bid, ver = q.get_nowait()
                except queue.Empty:
                    return
                raw = pp.get_osu_bytes(sid, bid, ver, songs_dir, fetch_remote=True, save_disk=False, stop=stop)
                if raw is not None and not stop.is_set():
                    if on_raw is not None:
                        try:
                            on_raw(sid, bid, raw)
                        except Exception:
                            pass
                    triple = analyze_osu_style(raw)
                    if triple is not None:
                        self.put_style(bid, triple, save=False)
                with self.lock:
                    self.style_done += 1
                    done_n = self.style_done
                if done_n % 40 == 0:
                    self.style_cache.save()

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.style_cache.save()
