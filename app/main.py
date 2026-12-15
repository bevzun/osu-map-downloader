"""osu! Map Downloader: desktop entry point (pywebview window + Python API for the web UI)."""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import webview  # noqa: E402

from core.analysis_store import AnalysisStore, get_or_extract  # noqa: E402
from core.beatmap_features import ANALYZER_VERSION, canonical_mods_str  # noqa: E402
from core.collections import collection_db_path, is_osu_running, read_collection_db, update_osu_collection  # noqa: E402
from core.downloader import Downloader, DownloadState  # noqa: E402
from core.library import Library, MetaCache, read_json_gz, write_json_gz  # noqa: E402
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
    detect_songs_dir,
    is_compiled,
    resource_dir,
)
from core.pp_calc import PPCalculator  # noqa: E402
from core.settings import Settings  # noqa: E402
from core.similarity import (  # noqa: E402
    build_player_analysis,
    build_training_specs,
    compare_profiles,
    find_similar_maps as rank_similar_maps,
)
from core.songs import scan_have  # noqa: E402
from core.updater import Updater  # noqa: E402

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
        self._state = DownloadState()
        self._dl = Downloader(self._state)
        self._pp = PPCalculator()
        self._analysis_store = AnalysisStore(data_dir() / "analysis_v2.sqlite")
        self._have: set[int] = set()
        self._failed_import: set[int] = set()
        self._load = {"busy": False, "stage": "", "n": 0, "error": "", "detail": ""}
        self._load_stop = threading.Event()
        self._size_stop = threading.Event()
        self._size_thread: threading.Thread | None = None
        self._style_stop = threading.Event()
        self._style_thread: threading.Thread | None = None
        self._bae_stop = threading.Event()
        self._bae_thread: threading.Thread | None = None
        self._bae_done = 0
        self._bae_total = 0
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
            self._start_local_style_scan()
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

    def _start_local_style_scan(self):
        self._lib.start_local_style_scan(self._pp, self._songs_dir())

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
            self._start_local_style_scan()
        return self.init()

    def detect_folder(self):
        d = detect_songs_dir()
        if d:
            self._settings.set(songs_dir=str(d))
            self.rescan_songs()
            self._start_local_style_scan()
        return self.init()

    def rescan_songs(self):
        self._have, self._failed_import = scan_have(self._songs_dir())
        return len(self._have)

    def open_url(self, url):
        if str(url).startswith(("https://osu.ppy.sh/", "https://osu.direct/", "https://github.com/", "https://www.youtube.com/")):
            webbrowser.open(url)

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
        self._lib.load_default()
        self._start_local_style_scan()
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

    def _bae_lookup_for_filters(self, filters) -> dict[int, dict] | None:
        f = self._lib.parse_filters(filters)
        bpm_on = f["bpm"][0] is not None or f["bpm"][1] is not None
        ar_on = f["ar"][0] is not None or f["ar"][1] is not None
        if not (bpm_on or ar_on):
            return None
        with self._lib.lock:
            bids = [
                int(d["id"])
                for s in self._lib.sets.values()
                for d in s.get("diffs") or []
                if d.get("id") and d.get("m") == 0
            ]
        return self._analysis_store.get_many_latest(bids, mods="NM", analyzer_version=ANALYZER_VERSION)

    def _meta_by_diff_snapshot(self) -> dict[int, dict]:
        out: dict[int, dict] = {}
        with self._lib.lock:
            for sid, s in self._lib.sets.items():
                for d in s.get("diffs") or []:
                    bid = d.get("id")
                    if bid:
                        out[int(bid)] = {
                            "id": int(bid),
                            "set_id": int(sid),
                            "v": d.get("v", ""),
                            "m": int(d.get("m") or 0),
                            "sr": d.get("sr", 0),
                            "len": d.get("len", 0),
                            "p": int(d.get("p") or 0),
                            "title": s.get("title", ""),
                            "artist": s.get("artist", ""),
                            "creator": s.get("creator", ""),
                        }
        return out

    def _current_profile_payload(self, label: str | None = None) -> dict:
        with self._lib.lock:
            src = dict(self._lib.source or {})
            has_playcounts = any(
                int(d.get("p") or 0) > 0
                for s in self._lib.sets.values()
                for d in s.get("diffs") or []
            )
            played_diffs: list[dict] = []
            for sid, s in self._lib.sets.items():
                for d in s.get("diffs") or []:
                    bid = d.get("id")
                    if not bid:
                        continue
                    plays = int(d.get("p") or 0)
                    if has_playcounts and plays <= 0:
                        continue
                    played_diffs.append({
                        "id": int(bid),
                        "set_id": int(sid),
                        "v": d.get("v", ""),
                        "m": int(d.get("m") or 0),
                        "sr": d.get("sr", 0),
                        "len": d.get("len", 0),
                        "p": plays if has_playcounts else int(s.get("plays") or 1),
                        "title": s.get("title", ""),
                        "artist": s.get("artist", ""),
                        "creator": s.get("creator", ""),
                    })
        return {
            "name": str(label or src.get("name") or APP_AUTHOR),
            "user_id": int(src.get("user_id") or 0),
            "source_kind": str(src.get("kind") or "default"),
            "country": str(src.get("country") or ""),
            "avatar": str(src.get("avatar") or ""),
            "history_mode": "playcount_only",
            "played_diffs": played_diffs,
        }

    # ---------------------------------------------------------- data
    def query(self, filters, sort="plays", offset=0, limit=60):
        bae_lookup = self._bae_lookup_for_filters(filters)
        return self._lib.query(filters, self._have, self._blocked() - self._have, sort, int(offset), int(limit), bae_lookup=bae_lookup)

    def set_details(self, set_id, mods=None, filters=None, show_all=False):
        try:
            sid = int(set_id)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_id"}
        with self._lib.lock:
            s = self._lib.sets.get(sid)
            if s is None:
                return {"ok": False, "error": "not_found"}
            snap = {
                "id": s["id"],
                "status": s.get("status", "graveyard"),
                "diffs": [dict(d) for d in s.get("diffs") or []],
            }
        total_diffs = len(snap["diffs"])
        diff_ok_fn = None
        if filters is not None:
            bae_lookup = self._bae_lookup_for_filters(filters)
            parsed = self._lib.parse_filters(filters)
            cand = self._lib._candidate_diffs(snap, parsed)
            cand_ids = {d.get("id") for d in cand}
            diff_ok_fn = lambda d: (d.get("id") in cand_ids) and self._lib._diff_ok(d, parsed, bae_lookup=bae_lookup)
            if not show_all:
                filtered = self._lib.matching_diffs(snap, parsed, bae_lookup=bae_lookup)
                if filtered:
                    snap["diffs"] = filtered
        norm_mods, diffs = self._pp.calculate_set(snap, mods or [], songs_dir=self._songs_dir(), diff_ok_fn=diff_ok_fn)
        mods_str = canonical_mods_str(norm_mods)[0]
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
            rec = None
            raw = self._pp.get_osu_bytes(snap["id"], bid, d.get("v", ""), self._songs_dir(), fetch_remote=False)
            if raw is not None:
                rec, _ = get_or_extract(self._analysis_store, raw, difficulty_id=bid, set_id=snap["id"], mods=norm_mods)
            else:
                rec = self._analysis_store.get_latest(bid, mods=mods_str, analyzer_version=ANALYZER_VERSION)
            if rec is not None:
                d["bae"] = {
                    "mods": rec["mods"],
                    "analyzer_version": rec["analyzer_version"],
                    "patterns": rec["patterns"],
                    "attributes": rec["attributes"],
                    "features": rec["features"],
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
        return {
            "version": self._lib.version,
            "source": self._lib.source,
            "load": self._load,
            "enrich": {"done": self._lib.enrich_done, "total": self._lib.enrich_total},
            "sizes": {"done": self._lib.size_done, "total": self._lib.size_total,
                      "running": bool(self._size_thread and self._size_thread.is_alive())},
            "styles": {"done": self._lib.style_done, "total": self._lib.style_total,
                       "running": bool(self._style_thread and self._style_thread.is_alive())},
            "bae": {"done": self._bae_done, "total": self._bae_total,
                    "running": bool(self._bae_thread and self._bae_thread.is_alive())},
            "player_style": self._lib.player_style(),
            "download": self._dl.progress(),
            "auto_collection": self._auto_col_result,
            "last_dl_count": len(self._last_dl_ids),
            "update": self._updater.status(self._settings.get("skipped_version", "")),
        }

    # ---------------------------------------------------------- BAE v2 & profile comparison
    def analyze_bae(self, filters=None, mods=None, limit=150):
        self.stop_bae()
        mods_str = canonical_mods_str(mods)[0]
        todo_all = self._lib.collect_style_todo(filters or {})
        # Collect ALL osu! diffs in profile lacking a BAE v2 record for mods (including ones with legacy style)
        f = self._lib.parse_filters(filters or {})
        todo: list[tuple[int, int, str]] = []
        seen: set[int] = set()
        with self._lib.lock:
            base_matched = [s for s in self._lib.sets.values() if self._lib.matches_base(s, f)]
            ordered = sorted(base_matched, key=self._lib._sort_key_fn("plays", lambda s: self._lib._candidate_diffs(s, f)))
            candidate_bids: list[tuple[int, int, str]] = []
            for s in ordered:
                sid = int(s["id"])
                for d in self._lib.base_matching_diffs(s, f):
                    bid = d.get("id")
                    if d.get("m") == 0 and bid and int(bid) not in seen:
                        seen.add(int(bid))
                        candidate_bids.append((sid, int(bid), d.get("v", "")))
        for sid, bid, ver in todo_all:
            if bid not in seen:
                seen.add(bid)
                candidate_bids.append((sid, bid, ver))

        existing = self._analysis_store.get_many_latest(
            [bid for _sid, bid, _ver in candidate_bids],
            mods=mods_str,
            analyzer_version=ANALYZER_VERSION,
        )
        todo = [item for item in candidate_bids if item[1] not in existing][: max(1, int(limit or 150))]
        self._bae_total = len(todo)
        self._bae_done = 0
        if not todo:
            return 0

        self._bae_stop = threading.Event()
        stop = self._bae_stop
        songs = self._songs_dir()

        def worker():
            for sid, bid, ver in todo:
                if stop.is_set():
                    break
                raw = self._pp.get_osu_bytes(sid, bid, ver, songs, fetch_remote=True, save_disk=False, stop=stop)
                if raw is not None and not stop.is_set():
                    get_or_extract(self._analysis_store, raw, difficulty_id=bid, set_id=sid, mods=mods_str)
                self._bae_done += 1

        self._bae_thread = threading.Thread(target=worker, daemon=True)
        self._bae_thread.start()
        return len(todo)

    def stop_bae(self):
        self._bae_stop.set()

    def player_analysis(self, mods=None):
        mods_str = canonical_mods_str(mods)[0]
        prof = self._current_profile_payload()
        bids = [int(d["id"]) for d in prof["played_diffs"] if d.get("id")]
        fmap = self._analysis_store.get_many_latest(bids, mods=mods_str, analyzer_version=ANALYZER_VERSION)
        res = build_player_analysis(prof["played_diffs"], fmap, history_mode=prof["history_mode"], mods=mods_str)
        res["profile"] = {k: prof[k] for k in ("name", "user_id", "source_kind", "country", "avatar", "history_mode")}
        res["db_stats"] = self._analysis_store.stats()
        return res

    def save_player_profile(self, label=None):
        prof = self._current_profile_payload(label=label)
        bids = [int(d["id"]) for d in prof["played_diffs"] if d.get("id")]
        fmap = self._analysis_store.get_many_latest(bids, mods="NM", analyzer_version=ANALYZER_VERSION)
        analysis = build_player_analysis(prof["played_diffs"], fmap, history_mode=prof["history_mode"], mods="NM")
        saved = self._analysis_store.save_profile(
            name=prof["name"],
            user_id=prof["user_id"],
            source_kind=prof["source_kind"],
            country=prof["country"],
            avatar=prof["avatar"],
            history_mode=prof["history_mode"],
            played_diffs=prof["played_diffs"],
            summary={
                "coverage": analysis["coverage"],
                "preferences": {k: v for k, v in (analysis["preferences"] or {}).items() if k != "feature_centroid"},
                "skills": {k: v for k, v in (analysis["skills"] or {}).items() if k != "feature_centroid"},
                "limitations": analysis["limitations"],
            },
        )
        return {"ok": True, "profile": {k: saved[k] for k in ("profile_id", "name", "user_id", "source_kind", "saved_at", "summary")}}

    def list_player_profiles(self):
        return self._analysis_store.list_profiles()

    def delete_player_profile(self, profile_id):
        return {"ok": self._analysis_store.delete_profile(str(profile_id))}

    def compare_player_profiles(self, profile_a_id="current", profile_b_id="", mods=None, filters=None, weights=None, limit=40):
        mods_str = canonical_mods_str(mods)[0]
        prof_a = self._current_profile_payload() if profile_a_id in ("", "current", None) else self._analysis_store.get_profile(str(profile_a_id))
        prof_b = self._current_profile_payload() if profile_b_id in ("current",) else self._analysis_store.get_profile(str(profile_b_id))
        if prof_a is None:
            return {"ok": False, "error": "profile_a_not_found"}
        if prof_b is None:
            return {"ok": False, "error": "profile_b_not_found"}
        res = compare_profiles(
            prof_a,
            prof_b,
            self._analysis_store,
            mods=mods_str,
            filters=filters,
            weights=weights,
            limit=int(limit or 40),
        )
        res["ok"] = True
        return res

    def find_similar_maps(self, beatmap_id, set_id=0, mods=None, filters=None, weights=None, limit=25):
        try:
            bid = int(beatmap_id)
            sid = int(set_id or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_id"}

        mods_str = canonical_mods_str(mods)[0]
        meta_map = self._meta_by_diff_snapshot()
        if sid <= 0 and bid in meta_map:
            sid = int(meta_map[bid].get("set_id") or 0)

        seed = self._analysis_store.get_latest(bid, mods=mods_str, analyzer_version=ANALYZER_VERSION)
        if seed is None and sid > 0:
            ver = meta_map.get(bid, {}).get("v", "")
            raw = self._pp.get_osu_bytes(sid, bid, ver, self._songs_dir(), fetch_remote=True, save_disk=False)
            if raw is not None:
                seed, _ = get_or_extract(self._analysis_store, raw, difficulty_id=bid, set_id=sid, mods=mods_str)

        if seed is None:
            return {"ok": False, "error": "seed_unavailable"}

        f_cfg = dict(filters or {})
        cands = self._analysis_store.query_candidates(
            mods=mods_str,
            sr=f_cfg.get("sr"),
            bpm=f_cfg.get("bpm"),
            ar=f_cfg.get("ar"),
            analyzer_version=ANALYZER_VERSION,
            limit=3000,
        )
        items = rank_similar_maps(seed, cands, meta_by_diff=meta_map, filters=f_cfg, weights=weights, limit=int(limit or 25))
        seed_meta = meta_map.get(bid) or {}
        return {
            "ok": True,
            "mods": mods_str,
            "seed": {
                "difficulty_id": bid,
                "set_id": sid,
                "version": seed_meta.get("v", ""),
                "title": seed_meta.get("title", ""),
                "artist": seed_meta.get("artist", ""),
                "stars": seed["attributes"]["stars"],
                "bpm": seed["attributes"]["bpm"],
                "ar": seed["attributes"]["ar"],
                "cs": seed["attributes"]["cs"],
                "patterns": seed["patterns"],
            },
            "candidate_pool_size": len(cands),
            "items": items,
        }

    def create_training_collection(self, name, items, replace=False):
        self.rescan_songs()
        d = self._songs_dir()
        specs = build_training_specs(items or [])
        if not specs:
            return {"ok": False, "error": "no_maps"}
        return update_osu_collection(d, name, specs, only_matching=True, replace=bool(replace))

    def analyze_styles(self, filters, sort="plays"):
        self.stop_styles()
        todo = self._lib.collect_style_todo(filters, sort)
        if not todo:
            self._lib.style_total = 0
            self._lib.style_done = 0
            return 0
        self._style_stop = threading.Event()
        self._style_thread = threading.Thread(
            target=self._lib.analyze_styles_items,
            args=(todo, self._pp, self._songs_dir(), self._style_stop),
            daemon=True,
        )
        self._style_thread.start()
        return len(todo)

    def stop_styles(self):
        self._style_stop.set()

    def refine_sizes(self, filters):
        self.stop_sizes()
        items, _, f = self._lib.select(filters, self._have, self._blocked() - self._have)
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
        specs_all = self._lib.collection_specs(filters or {}, bae_lookup=self._bae_lookup_for_filters(filters or {}))
        have_matched = sum(1 for sid in specs_all if sid in self._have)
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
        f = filters or {}
        if scope == "last_download":
            target_ids = self._last_dl_ids & self._have
            specs = self._lib.collection_specs(f, set_ids=target_ids)
        else:
            all_specs = self._lib.collection_specs(f, bae_lookup=self._bae_lookup_for_filters(f))
            specs = {sid: sp for sid, sp in all_specs.items() if sid in self._have}
        return update_osu_collection(d, name, specs, only_matching=bool(only_matching), replace=bool(replace))

    def start_download(self, filters):
        d = self._songs_dir()
        if not d:
            return {"ok": False, "error": "no_folder"}
        self.stop_sizes()
        self.stop_styles()
        self.rescan_songs()
        filters_copy = dict(filters or {})
        items, total, f = self._lib.select(filters_copy, self._have, self._blocked() - self._have, bae_lookup=self._bae_lookup_for_filters(filters_copy))
        if not items:
            return {"ok": False, "error": "nothing"}

        self._last_dl_ids = set()
        self._auto_col_result = None

        def on_ok(sid: int):
            self._have.add(sid)
            self._last_dl_ids.add(sid)
            with self._lib.lock:
                self._lib.version += 1

        def on_done(dl_ids: list[int], _cancelled: bool):
            if not (self._settings.get("auto_collection") and dl_ids):
                return
            self.rescan_songs()
            specs = self._lib.collection_specs(filters_copy)
            target_specs = {sid: sp for sid, sp in specs.items() if sid in self._have}
            if not target_specs:
                target_specs = self._lib.collection_specs(filters_copy, set_ids=set(dl_ids) & self._have)
            col_name = (self._lib.source.get("name") or APP_AUTHOR).strip() or APP_AUTHOR
            self._auto_col_result = update_osu_collection(
                d, col_name, target_specs, only_matching=True, replace=False
            )

        ok = self._dl.start(items, d, f["video"], total, on_ok=on_ok, on_done=on_done)
        return {"ok": ok, "count": len(items)}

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
        api.stop_sizes()
        api.stop_styles()
        api.stop_bae()
        api._dl.cancel()
        api._updater.cancel()
        api._lib.stop_background()
        if api._style_thread and api._style_thread.is_alive():
            api._style_thread.join(timeout=3)
        if api._bae_thread and api._bae_thread.is_alive():
            api._bae_thread.join(timeout=3)
        api._cache.save()
        api._lib.style_cache.save()
        api._analysis_store.close()

    window.events.closing += on_closing
    debug = (not is_compiled()) and ("--debug" in sys.argv)
    webview.start(debug=debug, private_mode=False, storage_path=str(data_dir() / "webview"))


if __name__ == "__main__":
    main()
