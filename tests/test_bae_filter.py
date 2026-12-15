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

            # Mod-aware BPM filter: 1100 is 170 BPM in NM, but 255 BPM in DT!
            self.assertEqual([i["id"] for i in api.query({"bpm": [240, None], "mods": "DT"})["items"]], [1100])

            # Clean up thread check for analyze_bae
            self.assertEqual(api.analyze_bae({}, mods="NM", limit=10), 0)  # all 3 already cached
        finally:
            api._local_bae_stop.set()
            api.stop_bae()
            api._lib.stop_background()
            if api._local_bae_thread and api._local_bae_thread.is_alive():
                api._local_bae_thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
