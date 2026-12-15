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


if __name__ == "__main__":
    unittest.main()
