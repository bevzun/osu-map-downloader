"""Deterministic tests for BAE v2 feature extraction, mod awareness, SQLite caching, similarity, and comparison."""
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
    beat_length: float = 333.333,  # 180 BPM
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
        # Continuous 16-note 1/4 streams separated by 1/1 rests
        for i in range(count):
            x = 120 + (i % 16) * 20
            y = 192 + ((i % 4) - 2) * 14
            lines.append(f"{x},{y},{int(t)},1,0,0:0:0:0:")
            t += step_half if (i % 16 == 15) else step_quarter
    elif pattern == "mixed_runs":
        # Deterministic: 1 double (2 notes), 1 triple (3 notes), 1 burst (6 notes), 1 stream (10 notes)
        groups = [2, 3, 6, 10]
        x = 80
        for g in groups:
            for k in range(g):
                lines.append(f"{x + k * 22},200,{int(t)},1,0,0:0:0:0:")
                t += step_quarter
            t += int(round(beat_length * 2.0))
            x += 40
    elif pattern == "tech":
        # 1/3 triplets + curved/repeat sliders + SV changes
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


class TestBaeFeaturesAndStore(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="osu_bae_test_"))
        self._old_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = str(self._tmp)

    def tearDown(self):
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_extract_features_and_objective_pattern_counts(self):
        from core.beatmap_features import ANALYZER_VERSION, FEATURE_NAMES, extract_beatmap_features, feature_vector

        jump_osu = make_synthetic_osu(pattern="jump", count=40, bid=101, sid=201)
        stream_osu = make_synthetic_osu(pattern="stream", count=48, bid=102, sid=202)
        runs_osu = make_synthetic_osu(pattern="mixed_runs", bid=103, sid=203)
        tech_osu = make_synthetic_osu(pattern="tech", count=36, bid=104, sid=204)

        rj = extract_beatmap_features(jump_osu, difficulty_id=101, set_id=201)
        rs = extract_beatmap_features(stream_osu, difficulty_id=102, set_id=202)
        rr = extract_beatmap_features(runs_osu, difficulty_id=103, set_id=203)
        rt = extract_beatmap_features(tech_osu, difficulty_id=104, set_id=204)

        self.assertIsNotNone(rj)
        self.assertIsNotNone(rs)
        self.assertIsNotNone(rr)
        self.assertIsNotNone(rt)

        self.assertEqual(rj["mods"], "NM")
        self.assertEqual(rj["analyzer_version"], ANALYZER_VERSION)
        self.assertEqual(len(feature_vector(rj["features"])), len(FEATURE_NAMES))

        # Jumps vs streams separation
        self.assertGreater(rj["patterns"]["jumps"], 30)
        self.assertEqual(rj["patterns"]["streams"], 0)
        self.assertGreater(rs["patterns"]["streams"], 0)
        self.assertGreater(rs["patterns"]["longest_stream"], 9)
        self.assertGreater(rj["features"]["jump_density"], rs["features"]["jump_density"])
        self.assertGreater(rs["features"]["stream_density"], rj["features"]["stream_density"])

        # Exact objective run counts on mixed_runs (1 double, 1 triple, 1 burst, 1 stream of 10)
        self.assertEqual(rr["patterns"]["doubles"], 1)
        self.assertEqual(rr["patterns"]["triples"], 1)
        self.assertEqual(rr["patterns"]["bursts"], 1)
        self.assertEqual(rr["patterns"]["streams"], 1)
        self.assertEqual(rr["patterns"]["longest_stream"], 10)

        # Tech map shows higher odd snap ratio & complex sliders
        self.assertGreater(rt["patterns"]["odd_snap_ratio"], rj["patterns"]["odd_snap_ratio"])
        self.assertGreater(rt["features"]["complex_slider_ratio"], 0.5)

    def test_mod_aware_extraction_dt_ht_hr_ez(self):
        from core.beatmap_features import extract_beatmap_features

        osu = make_synthetic_osu(pattern="jump", beat_length=333.333, cs=4.0, ar=9.0, od=8.0, count=40, bid=501)
        nm = extract_beatmap_features(osu, difficulty_id=501, mods=[])
        dt = extract_beatmap_features(osu, difficulty_id=501, mods=["DT"])
        ht = extract_beatmap_features(osu, difficulty_id=501, mods=["HT"])
        hr = extract_beatmap_features(osu, difficulty_id=501, mods=["HR"])
        ez = extract_beatmap_features(osu, difficulty_id=501, mods=["EZ"])

        # DT vs NM vs HT speed & attributes
        self.assertEqual(dt["mods"], "DT")
        self.assertEqual(ht["mods"], "HT")
        self.assertAlmostEqual(dt["features"]["bpm_effective"], nm["features"]["bpm_effective"] * 1.5, delta=1.0)
        self.assertAlmostEqual(ht["features"]["bpm_effective"], nm["features"]["bpm_effective"] * 0.75, delta=1.0)
        self.assertGreater(dt["features"]["ar_effective"], nm["features"]["ar_effective"])
        self.assertLess(ht["features"]["ar_effective"], nm["features"]["ar_effective"])
        self.assertLess(dt["features"]["drain_time_s"], nm["features"]["drain_time_s"])
        self.assertGreater(dt["features"]["stars"], nm["features"]["stars"])

        # HR shrinks circles (higher CS & higher normalized spacing) vs EZ enlarges circles
        self.assertEqual(hr["mods"], "HR")
        self.assertGreater(hr["features"]["cs_effective"], nm["features"]["cs_effective"])
        self.assertGreater(hr["patterns"]["jump_spacing_norm_p50"], nm["patterns"]["jump_spacing_norm_p50"])
        self.assertLess(ez["features"]["cs_effective"], nm["features"]["cs_effective"])
        self.assertLess(ez["patterns"]["jump_spacing_norm_p50"], nm["patterns"]["jump_spacing_norm_p50"])

    def test_sqlite_cache_key_and_invalidation(self):
        from core.analysis_store import AnalysisStore, get_or_extract

        store = AnalysisStore(self._tmp / "analysis.sqlite")
        try:
            osu_v1 = make_synthetic_osu(pattern="jump", ar=9.0, count=36, bid=777, sid=888)
            osu_v2 = make_synthetic_osu(pattern="jump", ar=9.3, count=36, bid=777, sid=888)

            rec1, hit1 = get_or_extract(store, osu_v1, difficulty_id=777, set_id=888, mods="NM")
            self.assertIsNotNone(rec1)
            self.assertFalse(hit1)

            # Same diff, same content_revision, same mods, same analyzer_version -> cache hit
            rec2, hit2 = get_or_extract(store, osu_v1, difficulty_id=777, set_id=888, mods=[])
            self.assertTrue(hit2)
            self.assertEqual(rec2["content_revision"], rec1["content_revision"])

            # Different mods -> cache miss and stored separately
            rec_dt, hit_dt = get_or_extract(store, osu_v1, difficulty_id=777, set_id=888, mods="DT")
            self.assertFalse(hit_dt)
            self.assertEqual(rec_dt["mods"], "DT")
            self.assertNotEqual(rec_dt["features"]["bpm_effective"], rec1["features"]["bpm_effective"])

            # Different content_revision -> invalidated / extracted cleanly
            rec_v2, hit_v2 = get_or_extract(store, osu_v2, difficulty_id=777, set_id=888, mods="NM")
            self.assertFalse(hit_v2)
            self.assertNotEqual(rec_v2["content_revision"], rec1["content_revision"])

            # Different analyzer_version -> cache miss
            rec_old, hit_old = get_or_extract(
                store, osu_v1, difficulty_id=777, set_id=888, mods="NM", analyzer_version="bae-v1.9"
            )
            self.assertFalse(hit_old)
            self.assertIsNotNone(rec_old)

            # Different difficulty_id -> cache miss
            _, hit_diff = get_or_extract(store, osu_v1, difficulty_id=778, set_id=888, mods="NM")
            self.assertFalse(hit_diff)

            # Candidate filtering by SR, BPM, AR
            cands_dt = store.query_candidates(mods="DT", bpm=(250.0, 300.0))
            self.assertTrue(any(c["difficulty_id"] == 777 and c["mods"] == "DT" for c in cands_dt))
            self.assertEqual(store.query_candidates(mods="DT", bpm=(400.0, 500.0)), [])
        finally:
            store.close()

    def test_optional_classifier_hook(self):
        from core.beatmap_features import extract_beatmap_features, register_classifier

        osu = make_synthetic_osu(pattern="jump", bid=901)
        try:
            register_classifier(lambda raw, feat, mods_str: {"tags": ["aim-jump"], "mods": mods_str})
            rec = extract_beatmap_features(osu, difficulty_id=901, mods="HD")
            self.assertEqual(rec["classifier"], {"tags": ["aim-jump"], "mods": "HD"})
        finally:
            register_classifier(None)


class TestSimilarityAndProfiles(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="osu_bae_sim_"))
        self._old_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = str(self._tmp)

    def tearDown(self):
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_weighted_normalized_similarity(self):
        from core.beatmap_features import extract_beatmap_features
        from core.similarity import find_similar_maps, similarity_score

        j1 = extract_beatmap_features(make_synthetic_osu(pattern="jump", beat_length=333.333, bid=1, sid=10))
        j2 = extract_beatmap_features(make_synthetic_osu(pattern="jump", beat_length=326.087, bid=2, sid=20))
        s1 = extract_beatmap_features(make_synthetic_osu(pattern="stream", beat_length=333.333, count=48, bid=3, sid=30))

        self.assertEqual(similarity_score(j1, j1)["score"], 1.0)
        sim_jj = similarity_score(j1, j2)
        sim_js = similarity_score(j1, s1)
        self.assertGreater(sim_jj["score"], sim_js["score"])
        self.assertGreaterEqual(sim_js["score"], 0.0)
        self.assertLessEqual(sim_jj["score"], 1.0)
        self.assertTrue(len(sim_js["reasons"]) > 0)

        ranked = find_similar_maps(j1, [s1, j2], limit=5)
        self.assertEqual([r["difficulty_id"] for r in ranked], [2, 3])

    def test_preferences_vs_skills_and_incomplete_history(self):
        from core.beatmap_features import extract_beatmap_features
        from core.similarity import build_player_analysis

        # 6 comfy lower-BPM/AR jump maps played heavily + 2 hard high-BPM/AR stream maps played rarely + 2 unanalyzed maps
        feats = {}
        played = []
        for idx in range(6):
            bid = 100 + idx
            osu = make_synthetic_osu(pattern="jump", beat_length=375.0, cs=4.0, ar=8.5, count=32, bid=bid, sid=1000 + idx)
            feats[bid] = extract_beatmap_features(osu, difficulty_id=bid, set_id=1000 + idx)
            played.append({"id": bid, "set_id": 1000 + idx, "v": "Hard", "m": 0, "p": 80})

        for idx in range(2):
            bid = 200 + idx
            osu = make_synthetic_osu(pattern="stream", beat_length=280.0, cs=4.2, ar=9.6, count=64, bid=bid, sid=2000 + idx)
            feats[bid] = extract_beatmap_features(osu, difficulty_id=bid, set_id=2000 + idx)
            played.append({"id": bid, "set_id": 2000 + idx, "v": "Expert", "m": 0, "p": 2})

        # Unanalyzed osu! maps reduce coverage to 80%
        played.append({"id": 301, "set_id": 3001, "v": "Missing", "m": 0, "p": 5})
        played.append({"id": 302, "set_id": 3002, "v": "Missing2", "m": 0, "p": 3})

        pa = build_player_analysis(played, feats, history_mode="playcount_only", mods="NM")
        self.assertIn("incomplete_playcount_only_history", pa["limitations"]["warnings"])
        self.assertTrue(pa["limitations"]["skills_inferred_from_playcount"])
        self.assertEqual(pa["coverage"]["analyzed_osu_diffs"], 8)
        self.assertEqual(pa["coverage"]["total_osu_diffs"], 10)
        self.assertAlmostEqual(pa["coverage"]["coverage_pct"], 80.0)

        # Preferences reflect heavily played jump comfort zone; skills reflect higher-SR / AR / stream capability
        self.assertGreater(pa["skills"]["sr_ceiling_p90"], pa["preferences"]["preferred_sr"])
        self.assertGreater(pa["skills"]["ar_capability"], pa["preferences"]["preferred_ar"])
        self.assertGreater(pa["skills"]["longest_stream_seen"], 10)

    def test_profile_persistence_comparison_and_training_specs(self):
        from core.analysis_store import AnalysisStore, get_or_extract
        from core.similarity import build_training_specs, compare_profiles

        store = AnalysisStore(self._tmp / "profiles.sqlite")
        try:
            # Populate store for diffs 1..5
            j1 = make_synthetic_osu(pattern="jump", beat_length=333.333, ar=9.2, bid=1, sid=11)
            j2 = make_synthetic_osu(pattern="jump", beat_length=325.0, ar=9.5, bid=2, sid=22)
            s1 = make_synthetic_osu(pattern="stream", beat_length=300.0, ar=9.6, count=48, bid=3, sid=33)
            t1 = make_synthetic_osu(pattern="tech", beat_length=360.0, ar=8.8, count=36, bid=4, sid=44)
            get_or_extract(store, j1, difficulty_id=1, set_id=11, mods="NM")
            get_or_extract(store, j2, difficulty_id=2, set_id=22, mods="NM")
            get_or_extract(store, s1, difficulty_id=3, set_id=33, mods="NM")
            get_or_extract(store, t1, difficulty_id=4, set_id=44, mods="NM")

            prof_a = store.save_profile(
                name="Player A",
                user_id=10,
                played_diffs=[{"id": 1, "set_id": 11, "v": "Jump1", "title": "Song 1", "artist": "Art", "m": 0, "sr": 5.0, "p": 30}],
                summary={},
                profile_id="prof_a",
            )
            prof_b = store.save_profile(
                name="Player B",
                user_id=20,
                played_diffs=[
                    {"id": 1, "set_id": 11, "v": "Jump1", "title": "Song 1", "artist": "Art", "m": 0, "sr": 5.0, "p": 10},
                    {"id": 2, "set_id": 22, "v": "Jump2", "title": "Song 2", "artist": "Art", "m": 0, "sr": 5.1, "p": 50},
                    {"id": 3, "set_id": 33, "v": "Stream1", "title": "Song 3", "artist": "Art", "m": 0, "sr": 5.4, "p": 25},
                    {"id": 4, "set_id": 44, "v": "Tech1", "title": "Song 4", "artist": "Art", "m": 0, "sr": 4.9, "p": 15},
                ],
                summary={},
                profile_id="prof_b",
            )
            self.assertEqual(len(store.list_profiles()), 2)

            cmp_all = compare_profiles(prof_a, prof_b, store, mods="NM", limit=10)
            self.assertEqual(cmp_all["overlap"], {"count_a": 1, "count_b": 4, "shared": 1, "only_a": 0, "only_b": 3, "jaccard": 0.25})
            # Map absent from A (diff 2, 3, 4) — jump map 2 should rank above stream/tech against jump player A
            rec_ids = [r["difficulty_id"] for r in cmp_all["recommendations"]]
            self.assertNotIn(1, rec_ids)
            self.assertEqual(rec_ids[0], 2)

            # Focus filter: streams + AR >= 9.5 -> only diff 3
            cmp_streams = compare_profiles(prof_a, prof_b, store, mods="NM", filters={"focus": "streams", "ar": [9.5, None]})
            self.assertEqual([r["difficulty_id"] for r in cmp_streams["recommendations"]], [3])

            specs = build_training_specs(cmp_streams["recommendations"])
            self.assertEqual(specs, {33: {"ids": {3}, "versions": {"stream1"}}})

            self.assertTrue(store.delete_profile("prof_a"))
            self.assertIsNone(store.get_profile("prof_a"))
        finally:
            store.close()


class TestApiBaeIntegration(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="osu_bae_api_"))
        self._old_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = str(self._tmp)

    def tearDown(self):
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_set_details_bpm_ar_filter_and_profile_compare_api(self):
        from core.collections import read_collection_db
        from main import Api

        songs = self._tmp / "Songs"
        set_dir_1 = songs / "1100 Jump Song"
        set_dir_2 = songs / "1200 Stream Song"
        set_dir_1.mkdir(parents=True)
        set_dir_2.mkdir(parents=True)

        osu_jump = make_synthetic_osu(pattern="jump", beat_length=352.94, ar=8.8, count=36, bid=1101, sid=1100, title="Jump Song")
        osu_stream = make_synthetic_osu(pattern="stream", beat_length=300.0, ar=9.6, count=48, bid=1201, sid=1200, title="Stream Song")
        (set_dir_1 / "jump.osu").write_bytes(osu_jump)
        (set_dir_2 / "stream.osu").write_bytes(osu_stream)

        api = Api()
        try:
            api._settings.set(songs_dir=str(songs))
            api._lib._set_data(
                {
                    1100: {
                        "id": 1100, "artist": "Art", "title": "Jump Song", "creator": "Map",
                        "status": "ranked", "video": False, "plays": 20, "full": True,
                        "diffs": [{"id": 1101, "v": "Insane", "m": 0, "sr": 5.0, "len": 15, "p": 20}],
                    },
                    1200: {
                        "id": 1200, "artist": "Art2", "title": "Stream Song", "creator": "Map2",
                        "status": "ranked", "video": False, "plays": 10, "full": True,
                        "diffs": [{"id": 1201, "v": "Expert", "m": 0, "sr": 5.3, "len": 15, "p": 10}],
                    },
                },
                {"kind": "player", "name": "Tester", "user_id": 42},
            )

            # set_details attaches BAE v2 patterns & attributes cleanly while preserving PP
            det1 = api.set_details(1100, mods=["NM"])
            det2 = api.set_details(1200, mods=["NM"])
            self.assertTrue(det1["ok"] and det2["ok"])
            self.assertIn("pp", det1["diffs"][0])
            self.assertIn("bae", det1["diffs"][0])
            self.assertGreater(det1["diffs"][0]["bae"]["patterns"]["jumps"], 25)
            self.assertGreater(det2["diffs"][0]["bae"]["patterns"]["streams"], 0)

            # BPM/AR filtering in Library.query works via SQLite cache
            q_hi_ar = api.query({"ar": [9.4, 10.5]})
            self.assertEqual([it["id"] for it in q_hi_ar["items"]], [1200])

            # Save profile & compare against a saved mentor profile with an extra map
            saved = api.save_player_profile("Tester")
            self.assertTrue(saved["ok"])
            self.assertEqual(len(api.list_player_profiles()), 1)

            # Add another analyzed map for mentor profile B (bid 1301)
            set_dir_3 = songs / "1300 Mentor Map"
            set_dir_3.mkdir(parents=True)
            osu_mentor = make_synthetic_osu(pattern="jump", beat_length=333.333, ar=9.3, count=36, bid=1301, sid=1300, title="Mentor Map")
            (set_dir_3 / "mentor.osu").write_bytes(osu_mentor)
            from core.analysis_store import get_or_extract
            get_or_extract(api._analysis_store, osu_mentor, difficulty_id=1301, set_id=1300, mods="NM")

            prof_b = api._analysis_store.save_profile(
                name="Mentor",
                user_id=99,
                played_diffs=[
                    {"id": 1101, "set_id": 1100, "v": "Insane", "m": 0, "sr": 5.0, "p": 5, "title": "Jump Song", "artist": "Art"},
                    {"id": 1301, "set_id": 1300, "v": "Extra", "m": 0, "sr": 5.2, "p": 35, "title": "Mentor Map", "artist": "Art3"},
                ],
                summary={},
                profile_id="mentor_99",
            )
            cmp_res = api.compare_player_profiles("current", prof_b["profile_id"], mods="NM")
            self.assertTrue(cmp_res["ok"])
            self.assertEqual([r["difficulty_id"] for r in cmp_res["recommendations"]], [1301])

            # Find similar maps
            sim_res = api.find_similar_maps(1101, set_id=1100, mods="NM")
            self.assertTrue(sim_res["ok"])
            self.assertTrue(len(sim_res["items"]) >= 1)

            # Create training collection directly in collection.db (with osu!.exe guard bypassed safely in test)
            import core.collections as cols
            orig_running = cols.is_osu_running
            cols.is_osu_running = lambda: False
            try:
                api._settings.set(songs_dir=str(songs))
                cres = api.create_training_collection("Training Jump", cmp_res["recommendations"], replace=True)
                self.assertTrue(cres["ok"], cres)
                _, db_cols = read_collection_db(self._tmp / "collection.db")
                self.assertEqual(db_cols[0][0], "Training Jump")
                self.assertEqual(len(db_cols[0][1]), 1)
            finally:
                cols.is_osu_running = orig_running
        finally:
            api._analysis_store.close()


if __name__ == "__main__":
    unittest.main()
