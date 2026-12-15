"""Deterministic tests for BAE v2 mod-aware map filtering, SQLite cache, and Api integration."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))


def make_synthetic_osu(
    *,
    pattern: str = "jump",
    beat_length: float = 333.333,
    cs: float = 4.0,
    ar: float = 9.0,
    od: float = 8.0,
    count: int = 40,
    bid: int = 1001,
    sid: int = 2001,
    title: str = "Test Song",
) -> bytes:
    """Build deterministic valid osu!standard .osu content for unit tests."""
    lines = [
        "osu file format v14",
        "",
        "[General]",
        "AudioFilename: audio.mp3",
        "Mode: 0",
        "",
        "[Metadata]",
        f"Title:{title}",
        "Artist:Test Artist",
        "Creator:Test Mapper",
        "Version:Insane",
        f"BeatmapID:{bid}",
        f"BeatmapSetID:{sid}",
        "",
        "[Difficulty]",
        "HPDrainRate:5",
        f"CircleSize:{cs}",
        f"OverallDifficulty:{od}",
        f"ApproachRate:{ar}",
        "SliderMultiplier:1.6",
        "SliderTickRate:1",
        "",
        "[TimingPoints]",
        f"0,{beat_length:.3f},4,1,0,100,1,0",
        "",
        "[HitObjects]",
    ]

    t = 1000.0
    step_half = round(beat_length * 0.5)
    step_quarter = round(beat_length * 0.25)
    step_third = round(beat_length / 3.0)

    if pattern == "jump":
        coords = [(80, 80), (420, 300), (100, 310), (430, 70)]
        for i in range(count):
            x, y = coords[i % len(coords)]
            lines.append(f"{x},{y},{int(t)},1,0,0:0:0:0:")
            t += step_half
    elif pattern == "stream":
        for i in range(count):
            x = 120 + (i % 16) * 20
            y = 192 + ((i % 4) - 2) * 14
            lines.append(f"{x},{y},{int(t)},1,0,0:0:0:0:")
            t += step_half if (i % 16 == 15) else step_quarter
    elif pattern == "mixed_runs":
        groups = [2, 2, 2, 3, 3, 6, 6, 10]
        x = 80
        for idx, g in enumerate(groups):
            bx = 80 + (idx % 3) * 80
            for k in range(g):
                lines.append(f"{bx + k * 22},200,{int(t)},1,0,0:0:0:0:")
                t += step_quarter
            t += int(round(beat_length * 2.0))
    elif pattern == "tech":
        lines.insert(lines.index("[HitObjects]") - 1, f"{int(t + 600)},-50,4,1,0,100,0,0")
        for i in range(count):
            x = 120 + (i % 5) * 65
            y = 100 + ((i * 2) % 4) * 55
            if i % 3 == 0:
                lines.append(f"{x},{y},{int(t)},2,0,B|{x + 60}:{y - 40}|{x + 120}:{y + 30},2,140")
                t += int(round(beat_length * 1.5))
            else:
                lines.append(f"{x},{y},{int(t)},1,0,0:0:0:0:")
                t += step_third if i % 2 == 0 else step_half
    else:
        raise ValueError(f"Unknown pattern: {pattern}")

    return ("\n".join(lines) + "\n").encode("utf-8")


class TestBaeMapFilters(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="osu_bae_flt_"))
        self._old_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = str(self._tmp)

    def tearDown(self):
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_extract_patterns_mods_and_matches_patterns(self):
        from core.beatmap_features import extract_beatmap_features, matches_patterns

        j_osu = make_synthetic_osu(pattern="jump", beat_length=333.333, cs=4.0, ar=9.0, bid=101, sid=201)
        s_osu = make_synthetic_osu(pattern="stream", beat_length=300.0, count=48, cs=4.2, ar=9.4, bid=102, sid=202)
        r_osu = make_synthetic_osu(pattern="mixed_runs", bid=103, sid=203)
        t_osu = make_synthetic_osu(pattern="tech", count=36, bid=104, sid=204)

        rj = extract_beatmap_features(j_osu, difficulty_id=101, set_id=201, mods="NM")
        rs = extract_beatmap_features(s_osu, difficulty_id=102, set_id=202, mods="NM")
        rr = extract_beatmap_features(r_osu, difficulty_id=103, set_id=203, mods="NM")
        rt = extract_beatmap_features(t_osu, difficulty_id=104, set_id=204, mods="NM")
        rj_dt = extract_beatmap_features(j_osu, difficulty_id=101, set_id=201, mods=["DT"])
        rj_hr = extract_beatmap_features(j_osu, difficulty_id=101, set_id=201, mods=["HR"])

        self.assertTrue(matches_patterns(rj, {"jumps"}))
        self.assertFalse(matches_patterns(rj, {"streams"}))
        self.assertTrue(matches_patterns(rs, {"streams"}))
        self.assertTrue(matches_patterns(rr, {"doubles_triples"}))
        self.assertTrue(matches_patterns(rr, {"bursts"}))
        self.assertTrue(matches_patterns(rt, {"tech"}))

        self.assertAlmostEqual(rj_dt["features"]["bpm_effective"], rj["features"]["bpm_effective"] * 1.5, delta=1.0)
        self.assertGreater(rj_hr["features"]["cs_effective"], rj["features"]["cs_effective"])
        self.assertGreater(rj_hr["patterns"]["jump_spacing_norm_p50"], rj["patterns"]["jump_spacing_norm_p50"])

    def test_sqlite_cache_invalidation_and_analyzed_ids(self):
        from core.analysis_store import AnalysisStore, get_or_extract

        store = AnalysisStore(self._tmp / "analysis.sqlite")
        osu_a = make_synthetic_osu(pattern="jump", ar=9.0, bid=501, sid=601)
        osu_b = make_synthetic_osu(pattern="jump", ar=9.4, bid=501, sid=601)

        r1, h1 = get_or_extract(store, osu_a, difficulty_id=501, set_id=601, mods="NM")
        self.assertIsNotNone(r1)
        self.assertFalse(h1)

        _, h2 = get_or_extract(store, osu_a, difficulty_id=501, set_id=601, mods=[])
        self.assertTrue(h2)

        _, h_dt = get_or_extract(store, osu_a, difficulty_id=501, set_id=601, mods="DT")
        self.assertFalse(h_dt)

        _, h_rev = get_or_extract(store, osu_b, difficulty_id=501, set_id=601, mods="NM")
        self.assertFalse(h_rev)

        _, h_ver = get_or_extract(store, osu_a, difficulty_id=501, set_id=601, mods="NM", analyzer_version="old-v1")
        self.assertFalse(h_ver)

        self.assertEqual(store.analyzed_diff_ids(mods="NM"), {501})
        self.assertEqual(store.analyzed_diff_ids(mods="DT"), {501})
        self.assertEqual(store.analyzed_diff_ids(mods="HR"), set())

    def test_api_bpm_ar_pattern_and_mod_filtering(self):
        from main import Api

        songs = self._tmp / "Songs"
        d1 = songs / "1100 Jump Song"
        d2 = songs / "1200 Stream Song"
        d3 = songs / "1300 Tech Song"
        d1.mkdir(parents=True)
        d2.mkdir(parents=True)
        d3.mkdir(parents=True)

        osu_jump = make_synthetic_osu(pattern="jump", beat_length=352.94, ar=8.8, count=36, bid=1101, sid=1100)  # 170 BPM NM, 255 DT
        osu_stream = make_synthetic_osu(pattern="stream", beat_length=300.0, ar=9.6, count=48, bid=1201, sid=1200)  # 200 BPM NM
        osu_tech = make_synthetic_osu(pattern="tech", beat_length=375.0, ar=8.5, count=36, bid=1301, sid=1300)  # 160 BPM NM
        (d1 / "jump.osu").write_bytes(osu_jump)
        (d2 / "stream.osu").write_bytes(osu_stream)
        (d3 / "tech.osu").write_bytes(osu_tech)

        api = Api()
        try:
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)
            api._settings.set(songs_dir=str(songs))
            api._lib._set_data(
                {
                    1100: {
                        "id": 1100, "artist": "A1", "title": "Jump Song", "creator": "M1",
                        "status": "ranked", "video": False, "plays": 20, "full": True,
                        "diffs": [{"id": 1101, "v": "Insane", "m": 0, "sr": 5.0, "len": 15, "p": 20}],
                    },
                    1200: {
                        "id": 1200, "artist": "A2", "title": "Stream Song", "creator": "M2",
                        "status": "ranked", "video": False, "plays": 15, "full": True,
                        "diffs": [{"id": 1201, "v": "Expert", "m": 0, "sr": 5.4, "len": 15, "p": 15}],
                    },
                    1300: {
                        "id": 1300, "artist": "A3", "title": "Tech Song", "creator": "M3",
                        "status": "ranked", "video": False, "plays": 10, "full": True,
                        "diffs": [{"id": 1301, "v": "Tech", "m": 0, "sr": 4.9, "len": 15, "p": 10}],
                    },
                },
                {"kind": "player", "name": "Tester", "user_id": 1},
            )
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

            # Populate NM + DT via set_details (preserving PP output and attaching BAE patterns)
            for sid in (1100, 1200, 1300):
                det = api.set_details(sid, mods=["NM"])
                self.assertTrue(det["ok"])
                self.assertIn("pp", det["diffs"][0])
                self.assertIn("bae", det["diffs"][0])
            api.set_details(1100, mods=["DT"])

            # Inactive filter preserves all 3 sets
            q_all = api.query({})
            self.assertEqual(q_all["matched"], 3)
            self.assertEqual(q_all["bae_analyzed"], 3)

            # Pattern filters
            self.assertEqual([i["id"] for i in api.query({"patterns": ["jumps"]})["items"]], [1100])
            self.assertEqual([i["id"] for i in api.query({"patterns": ["streams"]})["items"]], [1200])
            self.assertEqual([i["id"] for i in api.query({"patterns": ["tech"]})["items"]], [1300])

            # BPM / AR filters
            self.assertEqual([i["id"] for i in api.query({"bpm": [190, None]})["items"]], [1200])
            self.assertEqual([i["id"] for i in api.query({"ar": [9.4, None]})["items"]], [1200])

            # Mod-aware BPM filter: 1100 is 170 BPM NM -> 255 BPM DT; 1200 is 200 -> 300 DT; 1300 is 160 -> 240 DT!
            self.assertEqual([i["id"] for i in api.query({"bpm": [250, 260], "mods": "DT"})["items"]], [1100])
            self.assertEqual([i["id"] for i in api.query({"bpm": [240, None], "mods": "DT"})["items"]], [1100, 1200, 1300])

            # Clean up thread check for analyze_bae
            self.assertEqual(api.analyze_bae({}, mods="NM", limit=10), 0)  # all 3 already cached
        finally:
            api._local_bae_stop.set()
            api.stop_bae()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

    def test_bae_todo_unanalyzed_counts_and_analyze_missing_breadth_first(self):
        import threading
        from main import Api

        songs = self._tmp / "Songs"
        d_have = songs / "1100 Jump Song"
        d_have.mkdir(parents=True)
        osu_have = make_synthetic_osu(pattern="jump", beat_length=352.94, ar=8.8, count=36, bid=1101, sid=1100)
        (d_have / "jump.osu").write_bytes(osu_have)

        api = Api()
        try:
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)
            api._settings.set(songs_dir=str(songs))
            api.rescan_songs()
            api._lib._set_data(
                {
                    1100: {
                        "id": 1100, "artist": "A1", "title": "Have Set", "creator": "M1",
                        "status": "ranked", "video": False, "plays": 50, "full": True,
                        "diffs": [
                            {"id": 1101, "v": "Insane", "m": 0, "sr": 5.0, "len": 15, "p": 50},
                            {"id": 1102, "v": "Extra", "m": 0, "sr": 5.8, "len": 15, "p": 0},
                        ],
                    },
                    2100: {
                        "id": 2100, "artist": "A2", "title": "Missing A", "creator": "M2",
                        "status": "ranked", "video": False, "plays": 40, "full": True,
                        "diffs": [
                            {"id": 2101, "v": "Hard", "m": 0, "sr": 4.2, "len": 15, "p": 0},
                            {"id": 2102, "v": "Insane", "m": 0, "sr": 5.4, "len": 15, "p": 40},
                        ],
                    },
                    2200: {
                        "id": 2200, "artist": "A3", "title": "Missing B", "creator": "M3",
                        "status": "ranked", "video": False, "plays": 30, "full": True,
                        "diffs": [
                            {"id": 2201, "v": "Hard", "m": 0, "sr": 4.0, "len": 15, "p": 0},
                            {"id": 2202, "v": "Expert", "m": 0, "sr": 5.9, "len": 15, "p": 0},
                        ],
                    },
                },
                {"kind": "player", "name": "Tester", "user_id": 1},
            )
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

            # Index only 1101 locally; 1102 and missing sets remain unanalyzed.
            det = api.set_details(1100, mods=["NM"])
            self.assertTrue(det["ok"])

            q0 = api.query({"patterns": ["jumps"], "played_only": False})
            self.assertEqual(q0["count"], 0)
            self.assertEqual(q0["have"], 1)
            self.assertTrue(q0["bae_filter_active"])
            self.assertEqual(q0["bae_todo_unanalyzed_sets"], 2)
            self.assertEqual(q0["bae_todo_unanalyzed_diffs"], 4)

            requested = []
            req_lock = threading.Lock()
            barrier = threading.Event()

            def fake_get_osu_bytes(set_id, beatmap_id, version="", songs_dir=None, **kwargs):
                with req_lock:
                    requested.append((int(set_id), int(beatmap_id)))
                    if len(requested) >= 2:
                        barrier.set()
                return make_synthetic_osu(pattern="jump", beat_length=352.94, ar=8.8, count=36, bid=beatmap_id, sid=set_id)

            api._pp.get_osu_bytes = fake_get_osu_bytes
            scheduled = api.analyze_bae({"patterns": ["jumps"], "played_only": False}, mods="NM", limit=0, only_missing=True)
            self.assertEqual(scheduled, 4)
            if api._bae_thread:
                api._bae_thread.join(timeout=5)

            self.assertEqual(len(requested), 4)
            self.assertTrue(all(sid in (2100, 2200) for sid, _ in requested))
            # Breadth-first across sets: first wave pulls 1 diff from each missing set before second wave
            self.assertEqual({sid for sid, _ in requested[:2]}, {2100, 2200})
            self.assertEqual({bid for _, bid in requested[:2]}, {2102, 2202})

            # Also dual-cached styles & updated query counts
            self.assertIsNotNone(api._lib.style_cache.get(2102))
            q1 = api.query({"patterns": ["jumps"], "played_only": False})
            self.assertEqual(q1["count"], 2)
            self.assertEqual(q1["bae_todo_unanalyzed_sets"], 0)
            self.assertEqual(q1["bae_todo_unanalyzed_diffs"], 0)
        finally:
            api._local_bae_stop.set()
            api.stop_bae()
            api._lib.stop_background()
            if api._bae_thread and api._bae_thread.is_alive():
                api._bae_thread.join(timeout=2)
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

    def test_analyze_styles_cross_populates_analysis_store(self):
        from main import Api

        api = Api()
        try:
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)
            api._lib._set_data(
                {
                    3100: {
                        "id": 3100, "artist": "A4", "title": "Stream Song", "creator": "M4",
                        "status": "ranked", "video": False, "plays": 25, "full": True,
                        "diffs": [{"id": 3101, "v": "Stream", "m": 0, "sr": 5.5, "len": 20, "p": 25}],
                    },
                },
                {"kind": "player", "name": "Tester", "user_id": 1},
            )
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

            api._pp.get_osu_bytes = lambda sid, bid, version="", songs_dir=None, **kwargs: make_synthetic_osu(
                pattern="stream", beat_length=300.0, ar=9.6, count=48, bid=bid, sid=sid
            )
            n = api.analyze_styles({})
            self.assertEqual(n, 1)
            if api._style_thread:
                api._style_thread.join(timeout=5)

            self.assertIsNotNone(api._lib.style_cache.get(3101))
            self.assertIsNotNone(api._analysis_store.get_latest(3101, mods="NM"))
            q = api.query({"patterns": ["streams"]})
            self.assertEqual(q["count"], 1)
        finally:
            api._local_bae_stop.set()
            api.stop_styles()
            api.stop_bae()
            api._lib.stop_background()
            if api._style_thread and api._style_thread.is_alive():
                api._style_thread.join(timeout=2)
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

    def test_compact_bf_pack_and_library_nm_vs_dt(self):
        from core.beatmap_features import PATTERN_KEYS, extract_beatmap_features, matches_patterns, matches_patterns_compact, pack_bae_filter
        from core.library import Library, MetaCache

        recs = [
            extract_beatmap_features(make_synthetic_osu(pattern="jump", beat_length=352.94, ar=8.8, count=36, bid=4001, sid=4000), difficulty_id=4001, set_id=4000, mods="NM"),
            extract_beatmap_features(make_synthetic_osu(pattern="stream", beat_length=300.0, ar=9.6, count=48, bid=4002, sid=4000), difficulty_id=4002, set_id=4000, mods="NM"),
            extract_beatmap_features(make_synthetic_osu(pattern="mixed_runs", beat_length=333.33, ar=9.0, bid=4003, sid=4000), difficulty_id=4003, set_id=4000, mods="NM"),
            extract_beatmap_features(make_synthetic_osu(pattern="tech", beat_length=375.0, ar=8.5, count=36, bid=4004, sid=4000), difficulty_id=4004, set_id=4000, mods="NM"),
        ]
        for rec in recs:
            bf = pack_bae_filter(rec)
            self.assertIsNotNone(bf)
            for k in PATTERN_KEYS:
                self.assertEqual(matches_patterns_compact(bf, {k}), matches_patterns(rec, {k}))
            self.assertEqual(matches_patterns_compact(bf, {"jumps", "streams"}), matches_patterns(rec, {"jumps", "streams"}))

        lib = Library(MetaCache())
        lib._set_data(
            {
                4100: {
                    "id": 4100, "artist": "B1", "title": "Jump Baked", "creator": "M1",
                    "status": "ranked", "video": False, "plays": 10, "full": True,
                    "diffs": [{"id": 4001, "v": "Insane", "m": 0, "sr": 5.0, "len": 20, "p": 10, "bf": pack_bae_filter(recs[0])}],
                },
                4200: {
                    "id": 4200, "artist": "B2", "title": "Stream Baked", "creator": "M2",
                    "status": "ranked", "video": False, "plays": 8, "full": True,
                    "diffs": [{"id": 4002, "v": "Expert", "m": 0, "sr": 5.5, "len": 20, "p": 8, "bf": pack_bae_filter(recs[1])}],
                },
            },
            {"kind": "default", "name": "test"},
        )
        # Compact bf works in NM and automatically derives BPM/AR for DT, HR, HD, EZ, HT, and combos
        q_nm = lib.query({"patterns": ["jumps"], "mods": "NM"}, have=set())
        self.assertEqual(q_nm["count"], 1)
        self.assertEqual([i["id"] for i in q_nm["items"]], [4100])
        self.assertEqual(q_nm["bae_analyzed"], 2)
        self.assertEqual(q_nm["bae_todo_unanalyzed_sets"], 0)
        q_bpm = lib.query({"bpm": [195, None], "ar": [9.5, None], "mods": "NM"}, have=set())
        self.assertEqual([i["id"] for i in q_bpm["items"]], [4200])

        # NM jump map is 170 BPM / AR 8.8 -> in DT becomes 255 BPM / AR 10.20; HR becomes 170 BPM / AR 10.0; EZDT becomes 255 BPM / AR 6.4
        self.assertEqual(lib.query({"bpm": [240, None], "mods": "NM"}, have=set())["count"], 0)
        q_dt = lib.query({"patterns": ["jumps"], "bpm": [240, None], "ar": [10.0, None], "mods": "DT"}, have=set())
        self.assertEqual([i["id"] for i in q_dt["items"]], [4100])
        self.assertEqual(q_dt["bae_analyzed"], 2)
        self.assertEqual(q_dt["bae_todo_unanalyzed_sets"], 0)
        # Both 8.8 and 9.6 AR clamp to AR 10.0 in HR; adding pattern or BPM narrows to 4100 cleanly
        self.assertEqual([i["id"] for i in lib.query({"ar": [9.9, 10.01], "mods": "HR"}, have=set())["items"]], [4100, 4200])
        self.assertEqual([i["id"] for i in lib.query({"ar": [9.9, 10.01], "patterns": ["jumps"], "mods": "HR"}, have=set())["items"]], [4100])
        self.assertEqual([i["id"] for i in lib.query({"bpm": [290, None], "ar": [10.4, None], "mods": "HDDT"}, have=set())["items"]], [4200])
        self.assertEqual([i["id"] for i in lib.query({"bpm": [240, None], "ar": [7.2, 7.5], "mods": "EZDT"}, have=set())["items"]], [4100])

    def test_adjust_bpm_ar_for_mods_matches_rosu(self):
        from core.beatmap_features import adjust_bpm_ar_for_mods, extract_beatmap_features

        for ar_nm in (4.0, 8.8):
            raw = make_synthetic_osu(pattern="jump", beat_length=352.94, ar=ar_nm, count=36, bid=4501, sid=4500)
            nm_rec = extract_beatmap_features(raw, difficulty_id=4501, set_id=4500, mods="NM")
            bpm0 = nm_rec["attributes"]["bpm"]
            ar0 = nm_rec["attributes"]["ar"]
            for mod in ("NM", "HD", "HR", "DT", "HT", "EZ", "HDHR", "HDDT", "HRDT", "EZDT", "EZHT"):
                mod_rec = extract_beatmap_features(raw, difficulty_id=4501, set_id=4500, mods=mod)
                bpm_calc, ar_calc = adjust_bpm_ar_for_mods(bpm0, ar0, mod)
                self.assertAlmostEqual(bpm_calc, mod_rec["attributes"]["bpm"], delta=0.2, msg=f"BPM mismatch {mod} AR{ar_nm}")
                self.assertAlmostEqual(ar_calc, mod_rec["attributes"]["ar"], delta=0.02, msg=f"AR mismatch {mod} AR{ar_nm}")

    def test_api_single_nm_analysis_powers_all_mods(self):
        from main import Api

        api = Api()
        try:
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)
            api._lib._set_data(
                {
                    6100: {
                        "id": 6100, "artist": "M1", "title": "Single Analysis", "creator": "C1",
                        "status": "ranked", "video": False, "plays": 25, "full": True,
                        "diffs": [{"id": 6101, "v": "Insane", "m": 0, "sr": 5.1, "len": 20, "p": 25}],
                    },
                },
                {"kind": "player", "name": "Tester", "user_id": 1},
            )
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

            osu_bytes = make_synthetic_osu(pattern="jump", beat_length=352.94, ar=8.8, count=36, bid=6101, sid=6100)
            api._pp.get_osu_bytes = lambda sid, bid, version="", songs_dir=None, **kwargs: osu_bytes

            # Analyze once even if requested while DT was selected — caches under NM and powers every mod immediately
            n = api.analyze_bae({"mods": "DT"}, mods="DT", limit=0, only_missing=True, primary_only=True)
            self.assertEqual(n, 1)
            if api._bae_thread:
                api._bae_thread.join(timeout=5)

            q_hddt = api.query({"bpm": [240, None], "ar": [10.0, None], "patterns": ["jumps"], "mods": "HDDT"})
            self.assertEqual(q_hddt["count"], 1)
            self.assertEqual(q_hddt["bae_todo_unanalyzed_sets"], 0)
            self.assertEqual(api.analyze_bae({"mods": "DT"}, mods="DT"), 0)
        finally:
            api._local_bae_stop.set()
            api.stop_bae()
            api._lib.stop_background()
            if api._bae_thread and api._bae_thread.is_alive():
                api._bae_thread.join(timeout=2)
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

    def test_analyze_bae_primary_only_then_secondary(self):
        from main import Api

        api = Api()
        try:
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)
            api._lib._set_data(
                {
                    5100: {
                        "id": 5100, "artist": "P1", "title": "Set One", "creator": "C1",
                        "status": "ranked", "video": False, "plays": 30, "full": True,
                        "diffs": [
                            {"id": 5101, "v": "Hard", "m": 0, "sr": 4.1, "len": 20, "p": 0},
                            {"id": 5102, "v": "Insane", "m": 0, "sr": 5.3, "len": 20, "p": 30},
                        ],
                    },
                    5200: {
                        "id": 5200, "artist": "P2", "title": "Set Two", "creator": "C2",
                        "status": "ranked", "video": False, "plays": 20, "full": True,
                        "diffs": [
                            {"id": 5201, "v": "Normal", "m": 0, "sr": 3.0, "len": 20, "p": 0},
                            {"id": 5202, "v": "Expert", "m": 0, "sr": 5.9, "len": 20, "p": 0},
                        ],
                    },
                },
                {"kind": "player", "name": "Tester", "user_id": 1},
            )
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

            seen_bids = []
            import threading
            lk = threading.Lock()

            def fake_get(set_id, beatmap_id, version="", songs_dir=None, **kwargs):
                with lk:
                    seen_bids.append(int(beatmap_id))
                return make_synthetic_osu(pattern="jump", beat_length=352.94, ar=8.8, count=36, bid=beatmap_id, sid=set_id)

            api._pp.get_osu_bytes = fake_get

            # Pass 1: primary_only=True picks only 1 representative diff per unanalyzed set
            n1 = api.analyze_bae({"patterns": ["jumps"], "played_only": False}, mods="NM", limit=0, only_missing=True, primary_only=True)
            self.assertEqual(n1, 2)
            if api._bae_thread:
                api._bae_thread.join(timeout=5)
            self.assertEqual(set(seen_bids), {5102, 5202})
            self.assertEqual(api.query({"patterns": ["jumps"], "played_only": False})["count"], 2)

            # Pass 2: all sets already have a primary diff, so primary_only=True falls back to secondary diffs
            seen_bids.clear()
            n2 = api.analyze_bae({"patterns": ["jumps"], "played_only": False}, mods="NM", limit=0, only_missing=True, primary_only=True)
            self.assertEqual(n2, 2)
            if api._bae_thread:
                api._bae_thread.join(timeout=5)
            self.assertEqual(set(seen_bids), {5101, 5201})
        finally:
            api._local_bae_stop.set()
            api.stop_bae()
            api._lib.stop_background()
            if api._bae_thread and api._bae_thread.is_alive():
                api._bae_thread.join(timeout=2)
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

    def test_rate_limiter_try_acquire_and_balanced_fetch(self):
        from unittest.mock import patch
        from core.net import LIMITERS, RateLimiter
        from core.pp_calc import PPCalculator

        lim = RateLimiter(2, min_gap=0.0)
        ok1, _ = lim.try_acquire()
        ok2, _ = lim.try_acquire()
        ok3, delay3 = lim.try_acquire()
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertFalse(ok3)
        self.assertGreater(delay3, 0.0)

        # Balanced mode skips blocked/throttled osu.direct and immediately serves from osu.ppy.sh
        orig_direct = LIMITERS["osu.direct"]
        orig_ppy = LIMITERS["osu.ppy.sh.osu"]
        LIMITERS["osu.direct"] = RateLimiter(60, min_gap=0.25)
        LIMITERS["osu.ppy.sh.osu"] = RateLimiter(60, min_gap=0.0)
        try:
            LIMITERS["osu.direct"].block_for(10.0)
            called_urls = []

            class DummyResp:
                status_code = 200
                content = b"osu file format v14\n[General]\nMode: 0\n"
                headers = {}

            class DummySession:
                def get(self, url, timeout=15):
                    called_urls.append(url)
                    return DummyResp()

            pp = PPCalculator()
            with patch("core.pp_calc.session", return_value=DummySession()):
                raw = pp._fetch_public_osu(777, balanced=True)
            self.assertIsNotNone(raw)
            self.assertEqual(called_urls, ["https://osu.ppy.sh/osu/777"])
        finally:
            LIMITERS["osu.direct"] = orig_direct
            LIMITERS["osu.ppy.sh.osu"] = orig_ppy

    def test_sr_mods_key_and_mod_stars_store(self):
        from core.analysis_store import AnalysisStore
        from core.pp_calc import sr_mods_key

        self.assertEqual(sr_mods_key([]), ("NM", 0))
        self.assertEqual(sr_mods_key(["HD"]), ("NM", 0))
        self.assertEqual(sr_mods_key(["HD", "DT"]), ("DT", 64))
        self.assertEqual(sr_mods_key("HDHR"), ("HR", 16))
        self.assertEqual(sr_mods_key("FL"), ("FL", 1024))

        store = AnalysisStore(self._tmp / "sr.sqlite")
        store.put_mod_stars([(101, "DT", 7.124), (102, "DT", 6.5)])
        self.assertEqual(store.get_mod_stars([101, 102, 103], "DT"), {101: 7.12, 102: 6.5})
        self.assertEqual(store.get_mod_stars([101], "HR"), {})

    def test_api_calc_visible_sr_local_and_remote_streaming(self):
        from main import Api

        songs = self._tmp / "Songs"
        d_local = songs / "7100 Local Jump"
        d_local.mkdir(parents=True)
        osu_local = make_synthetic_osu(pattern="jump", beat_length=352.94, ar=8.8, count=36, bid=7101, sid=7100)
        (d_local / "local.osu").write_bytes(osu_local)
        osu_remote = make_synthetic_osu(pattern="stream", beat_length=300.0, ar=9.4, count=48, bid=7201, sid=7200)

        api = Api()
        try:
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)
            api._settings.set(songs_dir=str(songs))
            api.rescan_songs()
            api._lib._set_data(
                {
                    7100: {
                        "id": 7100, "artist": "L1", "title": "Local Jump", "creator": "M1",
                        "status": "ranked", "video": False, "plays": 20, "full": True,
                        "diffs": [{"id": 7101, "v": "Insane", "m": 0, "sr": 5.0, "len": 120, "p": 20}],
                    },
                    7200: {
                        "id": 7200, "artist": "R1", "title": "Remote Stream", "creator": "M2",
                        "status": "ranked", "video": False, "plays": 15, "full": True,
                        "diffs": [{"id": 7201, "v": "Expert", "m": 0, "sr": 5.4, "len": 180, "p": 15}],
                    },
                },
                {"kind": "player", "name": "Tester", "user_id": 1},
            )
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

            api._pp.get_osu_bytes = lambda sid, bid, ver="", songs_dir=None, **kwargs: (
                osu_remote if int(bid) == 7201 and kwargs.get("fetch_remote") else None
            )

            # Query HDDT before calculation: length is immediately adjusted (120/1.5=80, 180/1.5=120), sr_exact=False
            q0 = api.query({"mods": "HDDT"})
            by_id0 = {it["id"]: it for it in q0["items"]}
            self.assertEqual(by_id0[7100]["diffs"][0]["len"], 80)
            self.assertEqual(by_id0[7100]["diffs"][0]["base_len"], 120)
            self.assertFalse(by_id0[7100]["diffs"][0]["sr_exact"])

            v_before = api.status()["sr_version"]
            res = api.calc_visible_sr(
                [
                    {"sid": 7100, "diffs": [{"id": 7101, "v": "Insane"}]},
                    {"sid": 7200, "diffs": [{"id": 7201, "v": "Expert"}]},
                ],
                mods=["HD", "DT"],
            )
            self.assertEqual(res["sr_key"], "DT")
            # Local map SR returned synchronously
            self.assertIn("7101", res["values"])
            self.assertGreater(res["values"]["7101"], 5.0)
            self.assertEqual(res["pending"], 1)

            if api._sr_thread:
                api._sr_thread.join(timeout=5)
            self.assertGreater(api.status()["sr_version"], v_before)
            remote_sr_map = api.get_mod_sr([7201], mods=["HD", "DT"])
            self.assertIn("7201", remote_sr_map)
            self.assertGreater(remote_sr_map["7201"], 5.4)

            # Subsequent query({"mods": "HDDT"}) immediately serves exact cached SRs without calling set_details
            q1 = api.query({"mods": "HDDT"})
            by_id1 = {it["id"]: it for it in q1["items"]}
            self.assertTrue(by_id1[7100]["diffs"][0]["sr_exact"])
            self.assertEqual(by_id1[7100]["diffs"][0]["sr"], res["values"]["7101"])
            self.assertTrue(by_id1[7200]["diffs"][0]["sr_exact"])
            self.assertEqual(by_id1[7200]["diffs"][0]["sr"], remote_sr_map["7201"])
        finally:
            api._local_bae_stop.set()
            api.stop_sr()
            api.stop_bae()
            api._lib.stop_background()
            if api._sr_thread and api._sr_thread.is_alive():
                api._sr_thread.join(timeout=2)
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)

    def test_mod_aware_sr_and_len_filtering_and_sorting(self):
        from core.analysis_store import AnalysisStore
        from core.library import Library, MetaCache

        lib = Library(MetaCache())
        store = AnalysisStore(self._tmp / "mod_flt.sqlite")
        lib._set_data(
            {
                8100: {
                    "id": 8100, "artist": "HighNM", "title": "Should Exclude in DT", "creator": "M1",
                    "status": "ranked", "video": False, "plays": 50, "full": True,
                    "diffs": [{"id": 8101, "v": "Extra", "m": 0, "sr": 5.5, "len": 150, "p": 50}],
                },
                8200: {
                    "id": 8200, "artist": "LowNM", "title": "Should Match DT 5.0-6.1", "creator": "M2",
                    "status": "ranked", "video": False, "plays": 40, "full": True,
                    "diffs": [{"id": 8201, "v": "Hard", "m": 0, "sr": 3.8, "len": 120, "p": 40}],
                },
            },
            {"kind": "default", "name": "test"},
        )

        # Under DT, before exact calc: 5.5*1.44=7.92 (excluded from 5.0-6.1), 3.8*1.44=5.47 (included!)
        q_est = lib.query({"sr": [5.0, 6.1], "mods": "DT"}, have=set())
        self.assertEqual([i["id"] for i in q_est["items"]], [8200])
        self.assertFalse(q_est["items"][0]["diffs"][0]["sr_exact"])
        self.assertEqual(q_est["items"][0]["diffs"][0]["sr"], round(3.8 * 1.44, 2))

        # Length filter also scales by DT clock rate (120 / 1.5 = 80s <= 90s; in NM 120s > 90s)
        self.assertEqual([i["id"] for i in lib.query({"len": [0, 90], "mods": "NM"}, have=set())["items"]], [])
        self.assertEqual([i["id"] for i in lib.query({"len": [0, 90], "mods": "DT"}, have=set())["items"]], [8200])

        # Populate exact mod_stars in SQLite and verify exact filtering + sorting
        store.put_mod_stars([(8101, "DT", 7.75), (8201, "DT", 5.55)])
        mod_map = store.get_all_mod_stars("DT")
        q_exact = lib.query({"sr": [5.0, 6.1], "mods": "DT"}, have=set(), mod_sr_map=mod_map)
        self.assertEqual([i["id"] for i in q_exact["items"]], [8200])
        self.assertTrue(q_exact["items"][0]["diffs"][0]["sr_exact"])
        self.assertEqual(q_exact["items"][0]["diffs"][0]["sr"], 5.55)

        q_desc = lib.query({"mods": "DT"}, have=set(), sort="stars_desc", mod_sr_map=mod_map)
        self.assertEqual([i["id"] for i in q_desc["items"]], [8100, 8200])
        q_asc = lib.query({"mods": "DT"}, have=set(), sort="stars_asc", mod_sr_map=mod_map)
        self.assertEqual([i["id"] for i in q_asc["items"]], [8200, 8100])

    def test_ram_compact_cache_and_query_cancellation(self):
        from core.analysis_store import AnalysisStore
        from core.beatmap_features import extract_beatmap_features
        from core.library import Library, MetaCache
        from main import Api

        store = AnalysisStore(self._tmp / "ram_cache.sqlite")
        osu_jump = make_synthetic_osu(pattern="jump", beat_length=352.94, ar=8.8, count=36, bid=9101, sid=9100)
        osu_stream = make_synthetic_osu(pattern="stream", beat_length=300.0, ar=9.4, count=48, bid=9201, sid=9200)
        r1 = extract_beatmap_features(osu_jump, difficulty_id=9101, set_id=9100, mods="NM")
        r2 = extract_beatmap_features(osu_stream, difficulty_id=9201, set_id=9200, mods="NM")
        store.put_many([r1])

        # Warm compact RAM cache, then add a second entry and mod_stars and confirm cache updates without SQLite re-scan
        idx1 = store.get_compact_index("NM")
        self.assertIn(9101, idx1)
        self.assertNotIn(9201, idx1)
        store.put(r2)
        idx2 = store.get_compact_index("NM")
        self.assertIn(9201, idx2)
        # Previously published snapshot remains immutable for concurrent readers
        self.assertNotIn(9201, idx1)

        ms1 = store.get_all_mod_stars("DT")
        self.assertEqual(ms1, {})
        store.put_mod_stars([(9101, "DT", 7.12)])
        ms2 = store.get_all_mod_stars("DT")
        self.assertEqual(ms2, {9101: 7.12})
        self.assertEqual(ms1, {})

        # Library.query supports compact tuple index + cancellation
        lib = Library(MetaCache())
        lib._set_data(
            {
                9100: {
                    "id": 9100, "artist": "A", "title": "Jump", "creator": "M",
                    "status": "ranked", "video": False, "plays": 10, "full": True,
                    "diffs": [{"id": 9101, "v": "Insane", "m": 0, "sr": 5.0, "len": 120, "p": 10}],
                },
                9200: {
                    "id": 9200, "artist": "B", "title": "Stream", "creator": "M",
                    "status": "ranked", "video": False, "plays": 20, "full": True,
                    "diffs": [{"id": 9201, "v": "Extra", "m": 0, "sr": 5.4, "len": 150, "p": 20}],
                },
            },
            {"kind": "default", "name": "test"},
        )
        res_ok = lib.query({"patterns": ["streams"], "bpm": [195, 205]}, have=set(), bae_lookup=idx2)
        self.assertEqual([i["id"] for i in res_ok["items"]], [9200])
        res_stale = lib.query({"patterns": ["streams"]}, have=set(), bae_lookup=idx2, cancel_check=lambda: True)
        self.assertTrue(res_stale.get("stale"))

        # Api.query returns stale when a newer epoch overtakes it
        api = Api()
        try:
            api._local_bae_stop.set()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)
            # Fast pattern + mod query across the full 8,471-set default library should finish quickly
            import time as _time
            t0 = _time.perf_counter()
            q_def = api.query({"patterns": ["streams"], "bpm": [160, 220], "mods": "DT"}, limit=30, req_seq=42)
            elapsed = _time.perf_counter() - t0
            self.assertEqual(q_def.get("req_seq"), 42)
            self.assertFalse(q_def.get("stale", False))
            self.assertLess(elapsed, 0.5)
        finally:
            api._local_bae_stop.set()
            api.stop_sr()
            api.stop_bae()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
