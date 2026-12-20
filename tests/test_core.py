"""Unit tests for osu! Map Downloader core modules and main.Api."""
from __future__ import annotations

import json
import math
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parent.parent / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import main  # noqa: E402
from core import downloader, library, local_library, net, osu_api, paths, pp_calc, songs, style_calc  # noqa: E402


def _f(**kw) -> dict:
    base = {"sr": [0, 10], "len": [0, 600]}
    base.update(kw)
    return base


def _make_diff(bid: int, sr: float, length: int, mode: int = 0, version: str = "Normal", plays: int = 0, st: list[int] | None = None) -> dict:
    d = {"id": bid, "v": version, "m": mode, "sr": sr, "len": length, "p": plays}
    if st is not None:
        d["st"] = list(st)
    return d


def _make_set(
    sid: int,
    artist: str = "Artist",
    title: str = "Title",
    creator: str = "Mapper",
    status: str = "ranked",
    video: bool = False,
    plays: int = 10,
    diffs: list[dict] | None = None,
    full: bool = True,
    size: int | None = None,
    size_nv: int | None = None,
) -> dict:
    s = {
        "id": sid,
        "artist": artist,
        "title": title,
        "creator": creator,
        "status": status,
        "video": video,
        "plays": plays,
        "diffs": diffs if diffs is not None else [_make_diff(sid * 10 + 1, 4.5, 150)],
        "full": full,
    }
    if size is not None:
        s["size"] = size
    if size_nv is not None:
        s["size_nv"] = size_nv
    return s


class _FakeResponse:
    def __init__(self, status_code: int = 200, headers: dict | None = None, chunks: list[bytes] | None = None, on_iter=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks or []
        self._on_iter = on_iter

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def iter_content(self, chunk_size: int = 65536):
        for idx, chunk in enumerate(self._chunks):
            if self._on_iter is not None:
                self._on_iter(idx, chunk)
            yield chunk


class TestScanHave(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.songs_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_scan_have_variants_and_failed(self):
        # 1. Numeric folder
        (self.songs_dir / "12345 Artist - Title").mkdir()

        # 2. .osz file
        (self.songs_dir / "67890 Map.osz").write_bytes(b"PK\x03\x04")

        # 3. n-prefixed .osz file
        (self.songs_dir / "n11111 Map.osz").write_bytes(b"PK\x03\x04")

        # 4. Failed/ folder
        failed_dir = self.songs_dir / "Failed"
        failed_dir.mkdir()
        (failed_dir / "22222 Bad.osz").write_bytes(b"bad")

        # 5. Non-numeric folder containing .osu with BeatmapSetID in header
        custom_dir = self.songs_dir / "Artist - Title"
        custom_dir.mkdir()
        (custom_dir / "chart.osu").write_text(
            "osu file format v14\n\n[Metadata]\nTitle:Title\nBeatmapSetID: 33333\n",
            encoding="utf-8",
        )

        # Unrelated file with numeric prefix should not be counted as .osz
        (self.songs_dir / "99999 notes.txt").write_text("ignore", encoding="utf-8")

        have, failed = songs.scan_have(self.songs_dir)

        self.assertEqual(have, {12345, 67890, 11111, 33333})
        self.assertEqual(failed, {22222})
        self.assertNotIn(22222, have)

    def test_scan_have_empty_or_missing(self):
        self.assertEqual(songs.scan_have(None), (set(), set()))
        self.assertEqual(songs.scan_have(self.songs_dir / "does_not_exist"), (set(), set()))


class TestMetaCacheAndLibrary(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_path = Path(self._tmp.name)
        self._patch_data = mock.patch.object(library, "data_dir", return_value=self.data_path)
        self._patch_data.start()
        self.addCleanup(self._patch_data.stop)
        self.addCleanup(self._tmp.cleanup)

        self.cache = library.MetaCache()
        self.lib = library.Library(self.cache)
        self.addCleanup(self.lib.stop_background)

    def _load_sets(self, sets: list[dict]):
        self.lib._set_data({s["id"]: s for s in sets}, {"kind": "test", "name": "test"})

    def test_filtering_modes_sr_len_status_plays_search_skip_and_blocked(self):
        sets = [
            _make_set(100, artist="Camellia", title="Exit This Earth", creator="Atomosphere", status="ranked", plays=50,
                      diffs=[_make_diff(1, 5.2, 240, mode=0)]),
            _make_set(200, artist="xi", title="FREEDOM DiVE", creator="Nakagawa", status="approved", plays=80,
                      diffs=[_make_diff(2, 11.4, 700, mode=0)]),
            _make_set(300, artist="Mili", title="world.execute(me)", creator="Exa", status="wip", plays=20,
                      diffs=[_make_diff(3, 3.5, 180, mode=1)]),
            _make_set(400, artist="S3RL", title="Bass Slut", creator="Mapper4", status="graveyard", plays=5,
                      diffs=[_make_diff(4, 2.5, 120, mode=3)]),
        ]
        self._load_sets(sets)

        # Mode filter (taiko only)
        res = self.lib.query(_f(modes=[1]), have=set())
        self.assertEqual([i["id"] for i in res["items"]], [300])

        # Star range including open-ended 10+ and explicit numeric bounds above 10★
        res = self.lib.query(_f(sr=[10, 10]), have=set())
        self.assertEqual([i["id"] for i in res["items"]], [200])
        res_hi = self.lib.query(_f(sr=[8.0, 9.5]), have=set())
        self.assertEqual([i["id"] for i in res_hi["items"]], [])
        self._load_sets(sets + [
            {"id": 500, "artist": "X", "title": "Ultra", "creator": "M", "status": "ranked",
             "plays": 5, "diffs": [{"id": 51, "v": "X", "m": 0, "sr": 11.8, "len": 100, "p": 5},
                                   {"id": 52, "v": "Y", "m": 0, "sr": 12.5, "len": 100, "p": 5}]},
        ])
        res_above10 = self.lib.query(_f(sr=[11.5, 12.0]), have=set())
        self.assertEqual([i["id"] for i in res_above10["items"]], [500])
        self.assertEqual([d["id"] for d in res_above10["items"][0]["diffs"]], [51])
        self._load_sets(sets)

        # Length range including open-ended 600+ and marathon ranges (> 600s)
        res = self.lib.query(_f(len=[600, 600]), have=set())
        self.assertEqual([i["id"] for i in res["items"]], [200])
        self._load_sets(sets + [
            _make_set(600, artist="Marathon", title="Ten", status="ranked", plays=10,
                      diffs=[_make_diff(601, 5.0, 600, mode=0)]),
            _make_set(601, artist="Marathon", title="Twenty", status="ranked", plays=10,
                      diffs=[_make_diff(602, 5.0, 1200, mode=0)]),
            _make_set(602, artist="Marathon", title="Forty", status="ranked", plays=10,
                      diffs=[_make_diff(603, 5.0, 2400, mode=0)]),
        ])
        self.assertEqual([i["id"] for i in self.lib.query(_f(len=[900, 1800], len_exact=True), have=set())["items"]], [601])
        self.assertEqual([i["id"] for i in self.lib.query(_f(len=[1800, None], len_exact=True), have=set())["items"]], [602])
        self.assertEqual([i["id"] for i in self.lib.query(_f(len=[300, 600], len_exact=True), have=set())["items"]], [600])
        exact_600 = {i["id"] for i in self.lib.query(_f(len=[0, 600], len_exact=True), have=set())["items"]}
        self.assertIn(600, exact_600)
        self.assertNotIn(200, exact_600)
        self.assertNotIn(601, exact_600)
        self.assertNotIn(602, exact_600)
        self._load_sets(sets)

        # Status groups: approved -> ranked, wip -> pending
        res_ranked = self.lib.query(_f(statuses=["ranked"]), have=set())
        self.assertEqual({i["id"] for i in res_ranked["items"]}, {100, 200})

        res_pending = self.lib.query(_f(statuses=["pending"]), have=set())
        self.assertEqual({i["id"] for i in res_pending["items"]}, {300})

        # min_plays
        res_plays = self.lib.query(_f(min_plays=50), have=set())
        self.assertEqual({i["id"] for i in res_plays["items"]}, {100, 200})

        # Multi-word search across artist / title / creator / id
        res_search = self.lib.query(_f(search="camellia atomosphere 100"), have=set())
        self.assertEqual([i["id"] for i in res_search["items"]], [100])

        # skip_have & blocked vs have separation
        res_skip = self.lib.query(_f(skip_have=True), have={100}, blocked={200})
        self.assertEqual(res_skip["matched"], 4)
        self.assertEqual(res_skip["have"], 1)
        self.assertEqual(res_skip["blocked"], 1)
        self.assertEqual(res_skip["count"], 2)  # 300 and 400 only

        # Installed maps are always skipped from download queue even if skip_have=False is passed
        res_noskip = self.lib.query(_f(skip_have=False), have={100}, blocked={200})
        self.assertEqual(res_noskip["count"], 2)  # 300 and 400 only

        # Separate view="todo" and view="have" tabs
        res_todo = self.lib.query(_f(view="todo"), have={100}, blocked={200})
        self.assertEqual(res_todo["view"], "todo")
        self.assertEqual(res_todo["view_total"], 2)
        self.assertEqual({i["id"] for i in res_todo["items"]}, {300, 400})

        res_have = self.lib.query(_f(view="have"), have={100}, blocked={200})
        self.assertEqual(res_have["view"], "have")
        self.assertEqual(res_have["view_total"], 1)
        self.assertEqual([i["id"] for i in res_have["items"]], [100])

        # If a set is in both have and blocked, it counts as have (not blocked)
        res_overlap = self.lib.query(_f(skip_have=True), have={100}, blocked={100, 200})
        self.assertEqual(res_overlap["have"], 1)
        self.assertEqual(res_overlap["blocked"], 1)
        items_by_id = {i["id"]: i for i in res_overlap["items"]}
        self.assertTrue(items_by_id[100]["have"])
        self.assertTrue(items_by_id[100]["blocked"])
        self.assertFalse(items_by_id[200]["have"])
        self.assertTrue(items_by_id[200]["blocked"])

        # Omitted sr/len in parse_filters({}) should not crash
        res_empty = self.lib.query({}, have=set())
        self.assertEqual(res_empty["matched"], 4)

    def test_played_only_filtering_and_visible_diffs(self):
        # Set A (like quaver): unplayed easy (p=0), played insane (p=12), played extra (p=100)
        set_a = _make_set(1, title="Quaver", diffs=[
            _make_diff(11, 2.0, 60, plays=0, version="Easy"),
            _make_diff(12, 4.5, 60, plays=12, version="Insane"),
            _make_diff(13, 6.0, 60, plays=100, version="Extra"),
        ])
        # Set B (like Black Rover): unplayed normal (p=0), played extreme (p=50)
        set_b = _make_set(2, title="BlackRover", diffs=[
            _make_diff(21, 3.0, 88, plays=0, version="Normal"),
            _make_diff(22, 6.0, 88, plays=50, version="Extreme"),
        ])
        # Set C (default list style: all diffs have p=0)
        set_c = _make_set(3, title="DefaultList", diffs=[
            _make_diff(31, 3.5, 90, plays=0, version="Hard"),
            _make_diff(32, 6.5, 90, plays=0, version="Extra"),
        ])
        self._load_sets([set_a, set_b, set_c])

        # With sr=[0, 5.0] and played_only=True: Set A returns ONLY the played 4.5* diff; Set B does NOT match; Set C matches with 3.5*
        res_on = self.lib.query(_f(sr=[0, 5.0], played_only=True), have=set())
        by_id_on = {it["id"]: it for it in res_on["items"]}
        self.assertEqual(set(by_id_on.keys()), {1, 3})
        self.assertEqual(by_id_on[1]["total_diffs"], 3)
        self.assertEqual([d["id"] for d in by_id_on[1]["diffs"]], [12])
        self.assertEqual(by_id_on[3]["total_diffs"], 2)
        self.assertEqual([d["id"] for d in by_id_on[3]["diffs"]], [31])

        # With played_only=False: Set B also matches and returns its 3.0* diff
        res_off = self.lib.query(_f(sr=[0, 5.0], played_only=False), have=set())
        by_id_off = {it["id"]: it for it in res_off["items"]}
        self.assertEqual(set(by_id_off.keys()), {1, 2, 3})
        self.assertEqual([d["id"] for d in by_id_off[1]["diffs"]], [11, 12])
        self.assertEqual([d["id"] for d in by_id_off[2]["diffs"]], [21])

    def test_sorting_uses_matching_diffs(self):
        # Set 1 has an extreme low and extreme high diff that get filtered out depending on sr/len filter
        s1 = _make_set(1, diffs=[_make_diff(11, 1.0, 50), _make_diff(12, 8.0, 400)])
        s2 = _make_set(2, diffs=[_make_diff(21, 3.0, 150), _make_diff(22, 4.0, 180)])
        self._load_sets([s1, s2])

        # stars_asc with sr [2, 10]: matching diffs for s1=[8.0], s2=[3.0, 4.0] -> s2 (3.0) < s1 (8.0)
        res_asc = self.lib.query(_f(sr=[2, 10]), have=set(), sort="stars_asc")
        self.assertEqual([i["id"] for i in res_asc["items"]], [2, 1])

        # stars_desc with sr [0, 5]: matching diffs for s1=[1.0], s2=[3.0, 4.0] -> s2 (4.0) > s1 (1.0)
        res_desc = self.lib.query(_f(sr=[0, 5]), have=set(), sort="stars_desc")
        self.assertEqual([i["id"] for i in res_desc["items"]], [2, 1])

        # length with len [0, 200]: matching diffs for s1=[50], s2=[150, 180] -> s2 (180) > s1 (50)
        res_len = self.lib.query(_f(len=[0, 200]), have=set(), sort="length")
        self.assertEqual([i["id"] for i in res_len["items"]], [2, 1])

    def test_set_size_cached_and_estimated(self):
        m = self.lib.size_model
        # Exact cached sizes when video=True on set
        s_cached = _make_set(10, video=True, size=9_000_000, size_nv=3_000_000, diffs=[_make_diff(1, 3.0, 200)])
        self.assertEqual(self.lib.set_size(s_cached, video=True), (9_000_000, True))
        self.assertEqual(self.lib.set_size(s_cached, video=False), (3_000_000, True))

        # Set without video falls back to size when size_nv is absent
        s_novid_cached = _make_set(11, video=False, size=2_500_000, diffs=[_make_diff(2, 3.0, 100)])
        self.assertEqual(self.lib.set_size(s_novid_cached, video=True), (2_500_000, True))
        self.assertEqual(self.lib.set_size(s_novid_cached, video=False), (2_500_000, True))

        # Estimated model with and without video
        s_est = _make_set(12, video=True, diffs=[_make_diff(3, 3.0, 100), _make_diff(4, 4.0, 200)])
        expected_nv = int(m["base"] + m["per_sec"] * 200)
        expected_v = int(m["base"] + m["per_sec"] * 200 + m["video_per_sec"] * 200)
        self.assertEqual(self.lib.set_size(s_est, video=False), (expected_nv, False))
        self.assertEqual(self.lib.set_size(s_est, video=True), (expected_v, False))

        # Set without video ignores video=True in estimated model
        s_est_nv = _make_set(13, video=False, diffs=[_make_diff(5, 3.0, 200)])
        self.assertEqual(self.lib.set_size(s_est_nv, video=True), (expected_nv, False))

    def test_metacache_multithreaded_save_stress(self):
        errors: list[Exception] = []
        n_threads = 8
        n_iters = 25

        def worker(tid: int):
            try:
                for i in range(n_iters):
                    sid = tid * 1000 + i
                    self.cache.put(_make_set(sid, title=f"Song {sid}"))
                    self.cache.put_size(sid, 5_000_000 + i, 2_000_000 + i)
                    self.cache.save()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])

        self.cache.save(force=True)
        reloaded = library.MetaCache()
        self.assertEqual(len(reloaded.sets), n_threads * n_iters)
        self.assertEqual(len(reloaded.sizes), n_threads * n_iters)

    def test_style_filtering_sorting_coverage_and_put_style(self):
        sets = [
            _make_set(1, plays=50, diffs=[_make_diff(11, 5.2, 120, mode=0, st=[72, 18, 10])]),
            _make_set(2, plays=80, diffs=[_make_diff(21, 5.5, 180, mode=0, st=[15, 75, 10])]),
            _make_set(3, plays=40, diffs=[_make_diff(31, 5.0, 150, mode=0, st=[20, 20, 60])]),
            _make_set(4, plays=60, diffs=[_make_diff(41, 5.3, 140, mode=0, st=[40, 40, 20])]),
            _make_set(5, plays=90, diffs=[_make_diff(51, 5.1, 130, mode=0)]),  # unanalyzed osu!
            _make_set(6, plays=70, diffs=[_make_diff(61, 4.0, 120, mode=1)]),  # taiko
        ]
        self._load_sets(sets)

        res_aim = self.lib.query(_f(styles=["aim"], style_min=45), have=set())
        self.assertEqual([i["id"] for i in res_aim["items"]], [1])
        self.assertEqual(res_aim["items"][0]["style"], {"aim": 72, "stream": 18, "tech": 10, "dom": "aim"})
        self.assertEqual(res_aim["style_eligible"], 5)
        self.assertEqual(res_aim["style_analyzed"], 4)
        self.assertEqual(res_aim["style_unanalyzed_diffs"], 1)

        res_stream = self.lib.query(_f(styles=["stream"], style_min=60), have=set())
        self.assertEqual([i["id"] for i in res_stream["items"]], [2])

        res_tech = self.lib.query(_f(styles=["tech"], style_min=55), have=set())
        self.assertEqual([i["id"] for i in res_tech["items"]], [3])

        res_hyb = self.lib.query(_f(styles=["hybrid"]), have=set())
        self.assertEqual([i["id"] for i in res_hyb["items"]], [4])

        # Multi-select OR: aim OR stream
        res_or = self.lib.query(_f(styles=["aim", "stream"], style_min=45), have=set())
        self.assertEqual({i["id"] for i in res_or["items"]}, {1, 2})

        # Sorting puts analyzed highest first, unanalyzed last
        res_sort_aim = self.lib.query(_f(modes=[0]), have=set(), sort="aim_desc")
        self.assertEqual([i["id"] for i in res_sort_aim["items"]], [1, 4, 3, 2, 5])

        res_sort_str = self.lib.query(_f(modes=[0]), have=set(), sort="stream_desc")
        self.assertEqual([i["id"] for i in res_sort_str["items"]], [2, 4, 3, 1, 5])

        res_sort_tech = self.lib.query(_f(modes=[0]), have=set(), sort="tech_desc")
        self.assertEqual([i["id"] for i in res_sort_tech["items"]], [3, 4, 2, 1, 5])

        # put_style updates diff & bumps version
        v_before = self.lib.version
        self.lib.put_style(51, [50, 30, 20], save=True)
        self.assertGreater(self.lib.version, v_before)
        res_aim2 = self.lib.query(_f(styles=["aim"], style_min=45), have=set())
        self.assertEqual({i["id"] for i in res_aim2["items"]}, {1, 5})

    def test_player_style_aggregation_and_cache_invalidation(self):
        # Player profile (has diffs with p > 0): ignores unplayed diffs and non-osu diffs
        sets = [
            _make_set(1, plays=100, diffs=[
                _make_diff(11, 5.2, 120, mode=0, plays=80, st=[75, 15, 10]),
                _make_diff(12, 3.0, 120, mode=0, plays=0, st=[10, 10, 80]),  # unplayed
            ]),
            _make_set(2, plays=60, diffs=[_make_diff(21, 5.0, 120, mode=0, plays=60)]),  # played, unanalyzed
            _make_set(3, plays=50, diffs=[_make_diff(31, 4.0, 120, mode=1, plays=50)]),  # taiko, ignored
        ]
        self._load_sets(sets)
        ps1 = self.lib.player_style()
        self.assertIsNotNone(ps1)
        self.assertEqual(ps1["archetype"], "aim")
        self.assertEqual(ps1["analyzed"], 1)
        self.assertEqual(ps1["total"], 2)  # only played osu! diffs 11 and 21

        # Calling put_style updates player_style and invalidates cached result
        self.lib.put_style(21, [10, 80, 10], save=False)
        ps2 = self.lib.player_style()
        self.assertEqual(ps2["analyzed"], 2)
        self.assertEqual(ps2["total"], 2)
        self.assertIn(ps2["archetype"], ("aim_stream", "allround", "aim", "stream"))

        # Default list style (all diffs p=0): uses per-set representative style and set plays
        def_sets = [
            _make_set(10, plays=100, diffs=[_make_diff(101, 5.0, 120, mode=0, plays=0, st=[15, 75, 10])]),
            _make_set(11, plays=50, diffs=[_make_diff(111, 5.0, 120, mode=0, plays=0)]),
        ]
        self._load_sets(def_sets)
        ps_def = self.lib.player_style()
        self.assertEqual(ps_def["archetype"], "stream")
        self.assertEqual(ps_def["analyzed"], 1)
        self.assertEqual(ps_def["total"], 2)


class TestDownloaderAndState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.data_path = self.base / "data"
        self.data_path.mkdir()
        self.songs_path = self.base / "Songs"
        self.songs_path.mkdir()

        self._patch_data = mock.patch.object(downloader, "data_dir", return_value=self.data_path)
        self._patch_data.start()
        self.addCleanup(self._patch_data.stop)

        # Ensure rate limiters never sleep or carry cooldown across tests
        self._patch_lim = mock.patch.object(downloader, "limiter_for", return_value=None)
        self._patch_lim.start()
        self.addCleanup(self._patch_lim.stop)
        self.addCleanup(self._tmp.cleanup)

        self.state = downloader.DownloadState()
        self.dl = downloader.Downloader(self.state)

    def _run_download(self, items: list[dict], fake_get, video: bool = True, on_ok=None):
        fake_sess = mock.MagicMock()
        fake_sess.get.side_effect = fake_get
        with mock.patch.object(downloader, "session", return_value=fake_sess):
            started = self.dl.start(items, str(self.songs_path), video=video, est_bytes=2048, on_ok=on_ok)
            self.assertTrue(started)
            self.dl.thread.join(timeout=5)
            self.assertFalse(self.dl.thread.is_alive())
        return fake_sess

    def test_200_valid_pk_zip_saves_osz_and_updates_progress(self):
        payload = b"PK\x03\x04" + b"x" * 1500
        ok_ids: list[int] = []

        def fake_get(url, **kwargs):
            return _FakeResponse(
                200,
                headers={"Content-Length": str(len(payload)), "Content-Disposition": 'attachment; filename="12345 Artist - Song.osz"'},
                chunks=[payload[:700], payload[700:]],
            )

        self._run_download([{"id": 12345, "title": "Artist - Song"}], fake_get, on_ok=ok_ids.append)

        saved = self.songs_path / "12345 Artist - Song.osz"
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.read_bytes(), payload)
        self.assertEqual(ok_ids, [12345])

        p = self.dl.progress()
        self.assertTrue(p["finished"])
        self.assertFalse(p["cancelled"])
        self.assertEqual(p["ok"], 1)
        self.assertEqual(p["bytes_done"], len(payload))

    def test_404_across_all_mirrors_marks_unavailable_and_missing(self):
        urls_called: list[str] = []

        def fake_get(url, **kwargs):
            urls_called.append(url)
            return _FakeResponse(404)

        self._run_download([{"id": 55555, "title": "Missing Map"}], fake_get)

        self.assertEqual(len(urls_called), len(net.MIRRORS))
        self.assertIn(55555, self.state.unavailable)
        self.assertIn(55555, self.state.skipped())
        p = self.dl.progress()
        self.assertEqual(p["missing"], 1)
        self.assertEqual(p["ok"], 0)

    def test_429_cooldown_falls_back_to_nerinyan(self):
        payload = b"PK\x03\x04" + b"y" * 1200
        urls_called: list[str] = []

        def fake_get(url, **kwargs):
            urls_called.append(url)
            if "osu.direct" in url:
                return _FakeResponse(429, headers={"Retry-After": "30"})
            if "nerinyan" in url:
                return _FakeResponse(200, headers={"Content-Length": str(len(payload))}, chunks=[payload])
            return _FakeResponse(500)

        self._run_download(
            [{"id": 111, "title": "Map 1"}, {"id": 222, "title": "Map 2"}],
            fake_get,
        )

        # Item 1 hits osu.direct (429) then nerinyan (200); item 2 skips osu.direct while on cooldown
        self.assertEqual(len(urls_called), 3)
        self.assertIn("osu.direct", urls_called[0])
        self.assertIn("nerinyan", urls_called[1])
        self.assertIn("nerinyan", urls_called[2])
        self.assertTrue((self.songs_path / "111.osz").is_file())
        self.assertTrue((self.songs_path / "222.osz").is_file())
        self.assertEqual(self.dl.progress()["ok"], 2)

    def test_invalid_non_pk_payload_fails_reaches_max_fails_and_reset_clears(self):
        bad_payload = b"<html>Not a zip</html>" * 100

        def fake_get(url, **kwargs):
            return _FakeResponse(200, headers={"Content-Length": str(len(bad_payload))}, chunks=[bad_payload])

        for attempt in range(1, downloader.MAX_FAILS + 1):
            self._run_download([{"id": 777, "title": "Broken"}], fake_get)
            self.assertEqual(self.state.fails.get(777), attempt)
            self.assertEqual(self.dl.progress()["failed"], 1)
            if attempt < downloader.MAX_FAILS:
                self.assertNotIn(777, self.state.skipped())

        self.assertIn(777, self.state.skipped())
        self.assertFalse((self.songs_path / "777.osz").exists())

        self.state.reset()
        self.assertEqual(self.state.fails, {})
        self.assertEqual(self.state.unavailable, set())
        self.assertNotIn(777, self.state.skipped())

    def test_pause_and_cancel_while_paused_exits_cleanly(self):
        paused_reached = threading.Event()

        def on_iter(idx, chunk):
            self.dl.pause()
            paused_reached.set()

        def fake_get(url, **kwargs):
            return _FakeResponse(
                200,
                headers={"Content-Length": "4096"},
                chunks=[b"PK\x03\x04" + b"z" * 1024, b"z" * 1024],
                on_iter=on_iter,
            )

        fake_sess = mock.MagicMock()
        fake_sess.get.side_effect = fake_get

        with mock.patch.object(downloader, "session", return_value=fake_sess):
            self.assertTrue(self.dl.start([{"id": 888, "title": "PauseTest"}], str(self.songs_path), True, 4096))
            self.assertTrue(paused_reached.wait(timeout=2))
            self.dl.cancel()
            self.dl.thread.join(timeout=2)

        self.assertFalse(self.dl.thread.is_alive())
        p = self.dl.progress()
        self.assertTrue(p["cancelled"])
        self.assertFalse(p["running"])
        self.assertTrue(p["finished"])
        self.assertFalse((self.songs_path / "888.osz.part").exists())

    def test_clear_finished(self):
        payload = b"PK\x03\x04" + b"a" * 1100

        def fake_get(url, **kwargs):
            return _FakeResponse(200, headers={"Content-Length": str(len(payload))}, chunks=[payload])

        self._run_download([{"id": 999, "title": "Done"}], fake_get)
        self.assertTrue(self.dl.progress()["finished"])
        self.dl.clear_finished()
        self.assertFalse(self.dl.progress()["finished"])

    def test_enqueue_appends_and_deduplicates_during_active_run(self):
        payload = b"PK\x03\x04" + b"a" * 1100
        first_started = threading.Event()
        allow_finish = threading.Event()

        def fake_get(url, **kwargs):
            if "/1001" in url:
                first_started.set()
                allow_finish.wait(timeout=3)
            return _FakeResponse(200, headers={"Content-Length": str(len(payload))}, chunks=[payload])

        fake_sess = mock.MagicMock()
        fake_sess.get.side_effect = fake_get
        done_ids: list[int] = []
        done_evt = threading.Event()

        with mock.patch.object(downloader, "session", return_value=fake_sess):
            self.assertTrue(
                self.dl.start(
                    [{"id": 1001, "title": "First"}],
                    str(self.songs_path),
                    True,
                    2000,
                    on_done=lambda ids, c: (done_ids.extend(ids), done_evt.set()),
                )
            )
            self.assertTrue(first_started.wait(timeout=2))
            self.assertTrue(self.dl.is_running())
            added = self.dl.enqueue(
                [{"id": 1001, "title": "Dup"}, {"id": 1002, "title": "Second"}],
                3000,
            )
            self.assertEqual(added, 1)
            p_mid = self.dl.progress()
            self.assertEqual(p_mid["total"], 2)
            self.assertEqual(p_mid["bytes_total"], 5000)
            allow_finish.set()
            self.assertTrue(done_evt.wait(timeout=4))
            self.dl.thread.join(timeout=2)

        self.assertEqual(done_ids, [1001, 1002])
        self.assertFalse(self.dl.is_running())

    def test_osu_direct_download_and_fallback_to_mirrors(self):
        # 1. osu!direct succeeds when protocol registered & osu! running & folder appears
        opened_uris: list[str] = []
        ok_ids: list[int] = []
        done_evt = threading.Event()

        def _fake_open(uri: str) -> bool:
            opened_uris.append(uri)
            d = self.songs_path / "103 Map"
            d.mkdir(parents=True, exist_ok=True)
            (d / "diff.osu").write_text("osu file format v14\n", encoding="utf-8")
            return True

        with mock.patch.object(downloader, "has_osu_protocol", return_value=True), \
             mock.patch.object(downloader, "is_osu_running", return_value=True), \
             mock.patch.object(downloader, "open_osu_uri", side_effect=_fake_open), \
             mock.patch.object(self.dl, "_fetch") as m_fetch:
            self.dl.start(
                [{"id": 103, "bid": 1031, "title": "Direct Map"}],
                str(self.songs_path),
                True,
                1000,
                on_ok=ok_ids.append,
                on_done=lambda _ids, _c: done_evt.set(),
                use_osu_direct=True,
                osu_direct_timeout=2.0,
                osu_direct_pace=0.0,
            )
            self.assertTrue(done_evt.wait(timeout=4))
            self.dl.thread.join(timeout=2)

        self.assertEqual(opened_uris, ["osu://dl/103"])
        self.assertEqual(ok_ids, [103])
        self.assertEqual(self.dl.progress()["ok"], 1)
        m_fetch.assert_not_called()

        # 2. Fallback to mirrors when osu! is not running
        done_evt2 = threading.Event()
        with mock.patch.object(downloader, "has_osu_protocol", return_value=True), \
             mock.patch.object(downloader, "is_osu_running", return_value=False), \
             mock.patch.object(downloader, "open_osu_uri") as m_open, \
             mock.patch.object(self.dl, "_download_one", return_value="ok") as m_dl_one:
            self.dl.start(
                [{"id": 204, "bid": 2041, "title": "Mirror Fallback"}],
                str(self.songs_path),
                True,
                1000,
                on_done=lambda _ids, _c: done_evt2.set(),
                use_osu_direct=True,
                osu_direct_timeout=0.1,
                osu_direct_pace=0.0,
            )
            self.assertTrue(done_evt2.wait(timeout=4))
            self.dl.thread.join(timeout=2)
        m_open.assert_not_called()
        m_dl_one.assert_called_once()

        # 3. Fallback to mirrors on timeout when nothing appears in Songs/
        done_evt3 = threading.Event()
        with mock.patch.object(downloader, "has_osu_protocol", return_value=True), \
             mock.patch.object(downloader, "is_osu_running", return_value=True), \
             mock.patch.object(downloader, "open_osu_uri", return_value=True) as m_open3, \
             mock.patch.object(self.dl, "_download_one", return_value="ok") as m_dl_one3:
            self.dl.start(
                [{"id": 305, "bid": 3051, "title": "Timeout Fallback"}],
                str(self.songs_path),
                True,
                1000,
                on_done=lambda _ids, _c: done_evt3.set(),
                use_osu_direct=True,
                osu_direct_timeout=0.1,
                osu_direct_pace=0.0,
            )
            self.assertTrue(done_evt3.wait(timeout=4))
            self.dl.thread.join(timeout=2)
        m_open3.assert_called_once_with("osu://dl/305")
        m_dl_one3.assert_called_once()

    def test_cancel_and_restart_skips_blocked_primary_mirror_immediately(self):
        lim = net.LIMITERS["osu.direct"]
        orig_blocked_until = lim.blocked_until
        orig_calls = list(lim.calls)

        def _restore_limiter():
            with lim.lock:
                lim.blocked_until = orig_blocked_until
                lim.calls = orig_calls

        self.addCleanup(_restore_limiter)

        lim.block_for(60)
        called_urls: list[str] = []

        def _fake_fetch(url: str, part: Path, sid: int):
            called_urls.append(url)
            part.write_bytes(b"PK" + b"\x00" * 1024)
            return "ok", f"{sid} Map.osz"

        done_evt = threading.Event()
        t0 = time.monotonic()
        with mock.patch.object(downloader, "limiter_for", side_effect=net.limiter_for), \
             mock.patch.object(self.dl, "_fetch", side_effect=_fake_fetch):
            started = self.dl.start(
                [{"id": 105, "title": "Skip Blocked Primary"}],
                str(self.songs_path),
                False,
                1026,
                on_done=lambda _ids, _c: done_evt.set(),
            )
            self.assertTrue(started)
            self.assertTrue(done_evt.wait(timeout=2.0))
            self.dl.thread.join(timeout=2.0)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(len(called_urls), 1)
        self.assertNotIn("osu.direct", called_urls[0])
        self.assertIn("nerinyan", called_urls[0])
        self.assertEqual(self.dl.progress()["ok"], 1)
        self.assertTrue((self.songs_path / "105 Map.osz").is_file())

        # Verify cancel() closes the active response and rapid cancel() + start() succeeds cleanly.
        entered_fetch = threading.Event()
        release_fetch = threading.Event()
        closed_evt = threading.Event()

        class _FakeResp:
            status_code = 200
            headers = {"Content-Length": "1026"}

            def iter_content(self, _chunk_size):
                entered_fetch.set()
                release_fetch.wait(timeout=3.0)
                return iter(())

            def close(self):
                closed_evt.set()
                release_fetch.set()

        fake_sess = mock.Mock()
        fake_sess.get.return_value = _FakeResp()
        done_restart = threading.Event()

        def _fast_fetch(url: str, part: Path, sid: int):
            part.write_bytes(b"PK" + b"\x00" * 1024)
            return "ok", f"{sid} Restarted.osz"

        with mock.patch.object(downloader, "session", return_value=fake_sess):
            self.assertTrue(
                self.dl.start(
                    [{"id": 106, "title": "Slow Stream"}],
                    str(self.songs_path),
                    False,
                    1026,
                )
            )
            self.assertTrue(entered_fetch.wait(timeout=2.0))
            self.dl.cancel()
            self.assertTrue(closed_evt.wait(timeout=2.0))
            with mock.patch.object(self.dl, "_fetch", side_effect=_fast_fetch):
                restarted = self.dl.start(
                    [{"id": 107, "title": "Restarted"}],
                    str(self.songs_path),
                    False,
                    1026,
                    on_done=lambda _ids, _c: done_restart.set(),
                )
                self.assertTrue(restarted)
                self.assertTrue(done_restart.wait(timeout=2.0))
                self.dl.thread.join(timeout=2.0)

        self.assertEqual(self.dl.progress()["ok"], 1)
        self.assertTrue((self.songs_path / "107 Restarted.osz").is_file())


class TestOsuApi(unittest.TestCase):
    def test_user_url_and_handle_parsing(self):
        cases = [
            ("https://osu.ppy.sh/users/2/osu", "/users/2", {"key": "id"}),
            ("http://osu.ppy.sh/u/2?x=1", "/users/2", {"key": "id"}),
            ("@peppy", "/users/peppy", {"key": "username"}),
            ("2", "/users/2", {"key": "id"}),
        ]
        for raw, expected_path, expected_params in cases:
            with self.subTest(raw=raw):
                api = osu_api.OsuApi("123", "secret_value")
                with mock.patch.object(api, "get", return_value={"id": 2, "username": "peppy"}) as m_get:
                    res = api.user(raw)
                self.assertEqual(res["id"], 2)
                m_get.assert_called_once_with(expected_path, expected_params)

    def test_user_numeric_falls_back_to_username_and_raises_not_found(self):
        api = osu_api.OsuApi("123", "secret_value")
        with mock.patch.object(api, "get", side_effect=[None, {"id": 99, "username": "1234"}]) as m_get:
            res = api.user("1234")
        self.assertEqual(res["id"], 99)
        self.assertEqual(m_get.call_args_list[0].args, ("/users/1234", {"key": "id"}))
        self.assertEqual(m_get.call_args_list[1].args, ("/users/1234", {"key": "username"}))

        with mock.patch.object(api, "get", return_value=None):
            with self.assertRaises(osu_api.ApiError) as ctx:
                api.user("nobody_here")
            self.assertEqual(ctx.exception.code, "user_not_found")


class TestMainApi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_path = self.root / "appdata"
        self.res_path = self.root / "res"
        self.songs_path = self.root / "Songs"
        self.data_path.mkdir()
        (self.res_path / "data").mkdir(parents=True)
        self.songs_path.mkdir()

        # Populate Songs with one installed set (101) and one failed-import set (102)
        (self.songs_path / "101 Installed - Map").mkdir()
        failed_dir = self.songs_path / "Failed"
        failed_dir.mkdir()
        (failed_dir / "102 Failed - Import.osz").write_bytes(b"bad")

        # Bundled default_list.json.gz with full=True so no background enrichment threads start
        default_sets = [
            _make_set(101, artist="Alpha", title="Installed", plays=100, full=True),
            _make_set(102, artist="Beta", title="FailedImport", plays=80, full=True),
            _make_set(103, artist="Gamma", title="Available", plays=60, full=True),
        ]
        library.write_json_gz(
            self.res_path / "data" / "default_list.json.gz",
            {"name": "Default Pack", "generated": "2026-01-01", "sets": default_sets},
        )

        # Pre-configure songs_dir in temp settings.json
        (self.data_path / "settings.json").write_text(
            json.dumps({"songs_dir": str(self.songs_path)}),
            encoding="utf-8",
        )

        patchers = [
            mock.patch("core.settings.data_dir", return_value=self.data_path),
            mock.patch("core.library.data_dir", return_value=self.data_path),
            mock.patch("core.library.resource_dir", return_value=self.res_path),
            mock.patch("core.style_calc.data_dir", return_value=self.data_path),
            mock.patch("core.downloader.data_dir", return_value=self.data_path),
            mock.patch("core.pp_calc.data_dir", return_value=self.data_path),
            mock.patch.object(main, "data_dir", return_value=self.data_path),
            mock.patch.object(main, "resource_dir", return_value=self.res_path),
            mock.patch.object(main, "detect_songs_dir", return_value=None),
            mock.patch("core.updater.Updater.check_async"),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)

        self.api = main.Api()
        self.addCleanup(self._cleanup_api)

    def _cleanup_api(self):
        self.api.stop_styles()
        if self.api._style_thread and self.api._style_thread.is_alive():
            self.api._style_thread.join(timeout=3)
        self.api._lib.stop_background()

    def test_init_set_lang_save_filters_status_and_query_have_vs_blocked(self):
        info = self.api.init()
        self.assertEqual(info["lang"], "uk")
        self.assertTrue(info["songs_ok"])
        self.assertEqual(info["total_sets"], 3)
        self.assertEqual(info["source"]["name"], "Default Pack")
        self.assertIn("player_style", info)

        self.api.set_lang("en")
        self.api.save_filters({"min_plays": 50, "skip_have": True})
        info2 = self.api.init()
        self.assertEqual(info2["lang"], "en")
        self.assertEqual(info2["filters"], {"min_plays": 50, "skip_have": True})

        q = self.api.query(_f())
        self.assertEqual(q["matched"], 3)
        self.assertEqual(q["have"], 1)
        self.assertEqual(q["blocked"], 1)
        self.assertEqual(q["count"], 1)  # only set 103 is downloadable
        by_id = {it["id"]: it for it in q["items"]}
        self.assertTrue(by_id[101]["have"])
        self.assertFalse(by_id[101]["blocked"])
        self.assertFalse(by_id[102]["have"])
        self.assertTrue(by_id[102]["blocked"])
        self.assertFalse(by_id[103]["have"])
        self.assertFalse(by_id[103]["blocked"])

        st = self.api.status()
        self.assertIn("version", st)
        self.assertIn("source", st)
        self.assertIn("load", st)
        self.assertIn("enrich", st)
        self.assertIn("sizes", st)
        self.assertIn("styles", st)
        self.assertIn("player_style", st)
        self.assertIn("download", st)

    def test_save_key_format_rejection_and_clear_download(self):
        with mock.patch.object(main, "OsuApi") as m_osu:
            self.assertEqual(self.api.save_key("not_a_number", "1234567890"), {"ok": False, "error": "format"})
            self.assertEqual(self.api.save_key("12345", "short"), {"ok": False, "error": "format"})
            self.assertEqual(self.api.save_key("", ""), {"ok": False, "error": "format"})
            m_osu.assert_not_called()

        self.api._dl.p["finished"] = True
        self.api._dl.p["running"] = False
        self.assertTrue(self.api.status()["download"]["finished"])
        self.api.clear_download()
        self.assertFalse(self.api.status()["download"]["finished"])

    def test_set_details_returns_pp_and_mods(self):
        osu_sample = (
            "osu file format v14\n\n[General]\nMode: 0\n\n[Metadata]\n"
            "Title:Available\nBeatmapID:1031\nBeatmapSetID:103\n\n"
            "[Difficulty]\nHPDrainRate:5\nCircleSize:4\nOverallDifficulty:8\nApproachRate:9\n"
            "SliderMultiplier:1.4\nSliderTickRate:1\n\n[TimingPoints]\n0,300,4,2,0,100,1,0\n\n"
            "[HitObjects]\n100,100,0,1,0,0:0:0:0:\n250,150,300,1,0,0:0:0:0:\n"
            "400,200,600,1,0,0:0:0:0:\n150,300,900,1,0,0:0:0:0:\n"
        )
        set_dir = self.songs_path / "103 Gamma - Available"
        set_dir.mkdir()
        (set_dir / "diff.osu").write_text(osu_sample, encoding="utf-8")
        # Set 103 in setUp has diff id=1 from _make_diff; adjust its id and add a second unplayed high-SR diff
        self.api._lib.sets[103]["diffs"][0]["id"] = 1031
        self.api._lib.sets[103]["diffs"][0]["p"] = 5
        self.api._lib.sets[103]["diffs"].append(_make_diff(1032, 7.5, 120, plays=0, version="Extra"))
        (set_dir / "diff2.osu").write_text(osu_sample.replace("BeatmapID:1031", "BeatmapID:1032"), encoding="utf-8")

        res = self.api.set_details(103, mods=["DT"], filters=_f(sr=[0, 5.0], played_only=True), show_all=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mods"], ["DT"])
        self.assertEqual(res["total_diffs"], 2)
        self.assertFalse(res["show_all"])
        self.assertEqual(len(res["diffs"]), 1)
        self.assertEqual(res["diffs"][0]["id"], 1031)
        self.assertTrue(res["diffs"][0]["ok"])
        d0 = res["diffs"][0]
        self.assertIn("pp", d0)
        self.assertIsNotNone(d0["pp"])
        self.assertLessEqual(d0["pp"]["95"], d0["pp"]["100"])

        res_all = self.api.set_details(103, mods=["DT"], filters=_f(sr=[0, 5.0], played_only=True), show_all=True)
        self.assertTrue(res_all["ok"])
        self.assertTrue(res_all["show_all"])
        self.assertEqual(res_all["total_diffs"], 2)
        self.assertEqual(len(res_all["diffs"]), 2)
        self.assertTrue(res_all["diffs"][0]["ok"])
        self.assertFalse(res_all["diffs"][1]["ok"])
        self.assertEqual(self.api.set_details(999999), {"ok": False, "error": "not_found"})

    def test_set_details_nm_caches_style_and_analyze_styles(self):
        # Build a valid >=5 object osu!standard chart
        objs = "\n".join(
            f"{100 + (i % 2) * 260},{100 + (i * 53) % 200},{i * 167},1,0,0:0:0:0:"
            for i in range(40)
        )
        osu_jumps = (
            "osu file format v14\n\n[General]\nMode: 0\n\n[Metadata]\n"
            "Title:Available\nBeatmapID:1031\nBeatmapSetID:103\n\n"
            "[Difficulty]\nHPDrainRate:5\nCircleSize:4\nOverallDifficulty:8\nApproachRate:9\n"
            "SliderMultiplier:1.8\nSliderTickRate:1\n\n[TimingPoints]\n0,333.333,4,2,0,100,1,0\n\n"
            f"[HitObjects]\n{objs}\n"
        )
        set_dir = self.songs_path / "103 Gamma - Available"
        set_dir.mkdir()
        (set_dir / "diff.osu").write_text(osu_jumps, encoding="utf-8")
        self.api._lib.sets[103]["diffs"][0]["id"] = 1031

        res_nm = self.api.set_details(103, mods=[])
        self.assertTrue(res_nm["ok"])
        d0 = res_nm["diffs"][0]
        self.assertIsNotNone(d0["style"])
        self.assertEqual(d0["style"]["aim"] + d0["style"]["stream"] + d0["style"]["tech"], 100)
        self.assertEqual(d0["style"]["dom"], "aim")

        # Persisted into Library so query() returns style & matches aim filter
        q = self.api.query(_f(styles=["aim"], style_min=45))
        self.assertEqual([it["id"] for it in q["items"]], [103])
        self.assertIsNotNone(q["items"][0]["style"])

        # analyze_styles runs cleanly in background with mocked remote fetch
        with mock.patch.object(self.api._pp, "_fetch_public_osu", return_value=osu_jumps.encode("utf-8")):
            n = self.api.analyze_styles(_f())
            self.assertGreaterEqual(n, 1)
            if self.api._style_thread:
                self.api._style_thread.join(timeout=5)
                self.assertFalse(self.api._style_thread.is_alive())
            self.assertEqual(self.api.status()["styles"]["done"], n)

    def test_enqueue_download_while_downloading(self):
        # Add another downloadable set 104 alongside 103
        self.api._lib.sets[104] = _make_set(104, artist="Delta", title="SecondAvailable", plays=40, full=True)
        with mock.patch.object(self.api._dl, "is_running", return_value=True), \
             mock.patch.object(self.api._dl, "queued_ids", return_value={103}), \
             mock.patch.object(self.api._dl, "enqueue", return_value=1) as m_enq:
            res = self.api.enqueue_download(_f())
        self.assertEqual(res, {"ok": True, "added": 1, "queued": True})
        queued_items = m_enq.call_args.args[0]
        self.assertEqual([it["id"] for it in queued_items], [104])

        # If all matching sets are already queued, returns already_queued
        with mock.patch.object(self.api._dl, "is_running", return_value=True), \
             mock.patch.object(self.api._dl, "queued_ids", return_value={103, 104}):
            res_empty = self.api.enqueue_download(_f())
        self.assertEqual(res_empty, {"ok": False, "error": "already_queued"})

    def test_open_in_osu_copies_title_and_focuses_or_launches_stable(self):
        self.assertEqual(self.api.open_in_osu("bad", None), {"ok": False, "error": "invalid_id"})
        self.assertEqual(self.api.open_in_osu(0, 0), {"ok": False, "error": "invalid_id"})
        self.assertEqual(self.api.open_in_osu(999999, None), {"ok": False, "error": "not_found"})

        self.api._lib.sets[123] = {
            "id": 123,
            "title": "Song Title",
            "artist": "Artist Name",
            "creator": "Mapper",
            "diffs": [{"id": 4567, "v": "Insane"}],
        }

        with mock.patch("main._copy_text_to_clipboard", return_value=True) as m_clip, \
             mock.patch("main._focus_osu_stable_window", return_value=True) as m_focus, \
             mock.patch("main._launch_osu_stable", return_value=True) as m_launch:
            res_set = self.api.open_in_osu(123, None)
            res_diff = self.api.open_in_osu(123, 4567)

        self.assertEqual(
            res_set,
            {"ok": True, "query": "Song Title", "copied": True, "focused": True, "launched": False},
        )
        self.assertEqual(
            res_diff,
            {"ok": True, "query": "Song Title Insane", "copied": True, "focused": True, "launched": False},
        )
        self.assertEqual([c.args[0] for c in m_clip.call_args_list], ["Song Title", "Song Title Insane"])
        self.assertEqual(m_focus.call_count, 2)
        m_launch.assert_not_called()

        with mock.patch("main._copy_text_to_clipboard", return_value=True), \
             mock.patch("main._focus_osu_stable_window", return_value=False), \
             mock.patch("main._launch_osu_stable", return_value=True) as m_launch2:
            res_launched = self.api.open_in_osu(123, None)
        self.assertEqual(
            res_launched,
            {"ok": True, "query": "Song Title", "copied": True, "focused": False, "launched": True},
        )
        m_launch2.assert_called_once()

    def test_api_local_view_query_overlap_and_details(self):
        # Populate self.api._local_lib directly with:
        # - sid 101 (also in pack, 200 plays in pack, 0 plays locally)
        # - sid 888 (local-only map, NOT in pack)
        # - sid -42 (local unsubmitted map, NOT in pack)
        osu_unsub = (
            "osu file format v14\n\n[General]\nMode: 0\n\n[Metadata]\n"
            "Title:Local Practice\nArtist:LocalArtist\nCreator:Me\nVersion:PracticeDiff\n"
            "BeatmapID:0\nBeatmapSetID:-1\n\n"
            "[Difficulty]\nHPDrainRate:5\nCircleSize:4\nOverallDifficulty:8\nApproachRate:9\n"
            "SliderMultiplier:1.4\nSliderTickRate:1\n\n[TimingPoints]\n0,300,4,2,0,100,1,0\n\n"
            "[HitObjects]\n100,100,0,1,0,0:0:0:0:\n250,150,300,1,0,0:0:0:0:\n"
            "400,200,600,1,0,0:0:0:0:\n150,300,900,1,0,0:0:0:0:\n"
        )
        unsub_dir = self.songs_path / "Local Practice Folder"
        unsub_dir.mkdir()
        (unsub_dir / "practice.osu").write_text(osu_unsub, encoding="utf-8")

        with self.api._local_lib.lock:
            self.api._local_lib.sets = {
                101: {
                    "id": 101,
                    "artist": "Alpha",
                    "title": "InstalledMap",
                    "creator": "M1",
                    "status": "ranked",
                    "video": False,
                    "plays": 0,
                    "last_played": 2000,
                    "folder": "101 Alpha - InstalledMap",
                    "diffs": [_make_diff(1011, 4.0, 120, mode=0, version="Hard", plays=0)],
                    "full": True,
                },
                888: {
                    "id": 888,
                    "artist": "LocalOnlyArtist",
                    "title": "MyLocalMap",
                    "creator": "LocalMapper",
                    "status": "loved",
                    "video": False,
                    "plays": 0,
                    "last_played": 5000,
                    "folder": "888 LocalOnlyArtist - MyLocalMap",
                    "diffs": [_make_diff(8881, 5.5, 180, mode=0, version="Extra", plays=0)],
                    "full": True,
                },
                -42: {
                    "id": -42,
                    "artist": "LocalArtist",
                    "title": "Local Practice",
                    "creator": "Me",
                    "status": "graveyard",
                    "video": False,
                    "plays": 0,
                    "last_played": 1000,
                    "folder": "Local Practice Folder",
                    "diffs": [{
                        "id": 0,
                        "v": "PracticeDiff",
                        "m": 0,
                        "sr": 3.2,
                        "len": 10,
                        "p": 0,
                        "osu_file": "practice.osu",
                    }],
                    "full": True,
                },
            }
            self.api._local_lib._rebuild_bid_index()
            self.api._local_lib.version += 1

        # min_plays=999 filters pack counts to 0, yet local installed maps (plays=0 locally) are still returned!
        res_hi_plays = self.api.query(_f(view="local", played_only=True, min_plays=999))
        self.assertEqual(res_hi_plays["local_count"], 3)
        self.assertEqual(res_hi_plays["matched"], 0)

        # Requesting view='local' with played_only=True & min_plays=0 shows all local sets and full pack overlap
        res_all = self.api.query(_f(view="local", played_only=True))
        self.assertEqual(res_all["view"], "local")
        self.assertEqual(res_all["local_count"], 3)
        self.assertEqual(res_all["local_total"], 3)
        self.assertEqual(res_all["matched"], 3)  # pack sets 101, 102, 103
        self.assertEqual(res_all["have"], 1)     # pack overlap: 101
        self.assertEqual(res_all["count"], 1)    # pack todo: 103
        by_id = {it["id"]: it for it in res_all["items"]}
        self.assertEqual(set(by_id), {101, 888, -42})
        self.assertTrue(by_id[101]["in_pack"])
        self.assertEqual(by_id[101].get("pack_plays"), 100)
        self.assertFalse(by_id[888]["in_pack"])
        self.assertFalse(by_id[-42]["in_pack"])

        # only_in_pack narrows items to pack overlap while keeping local_count=3
        res_overlap = self.api.query(_f(view="local", only_in_pack=True))
        self.assertEqual([it["id"] for it in res_overlap["items"]], [101])
        self.assertEqual(res_overlap["local_count"], 3)
        self.assertEqual(res_overlap["view_total"], 1)

        # Normal todo view also exposes local_count for the tab counter
        res_todo = self.api.query(_f(view="todo"))
        self.assertEqual(res_todo["local_count"], 3)

        # open_in_osu & set_details work for local-only and negative-ID unsubmitted sets
        with mock.patch("main._copy_text_to_clipboard", return_value=True), \
             mock.patch("main._focus_osu_stable_window", return_value=True):
            res_osu = self.api.open_in_osu(-42, None)
        self.assertTrue(res_osu["ok"])
        self.assertEqual(res_osu["query"], "Local Practice")

        det = self.api.set_details(-42, mods=["NM"], filters=_f(view="local"))
        self.assertTrue(det["ok"])
        self.assertEqual(len(det["diffs"]), 1)
        self.assertEqual(det["diffs"][0]["v"], "PracticeDiff")
        self.assertEqual(det["diffs"][0]["error"], "")

    def test_osu_direct_setting_and_open_uri(self):
        self.assertFalse(self.api.init()["use_osu_direct"])
        self.assertTrue(self.api.set_use_osu_direct(True))
        self.assertTrue(self.api.init()["use_osu_direct"])

        self.api._lib.sets[103]["diffs"][0]["id"] = 5441873
        with mock.patch.object(main, "has_osu_protocol", return_value=True), \
             mock.patch.object(main, "is_osu_running", return_value=True), \
             mock.patch.object(main, "open_osu_uri", return_value=True) as m_open:
            res = self.api.open_osu_direct(103, None)
        self.assertEqual(res, {"ok": True, "uri": "osu://dl/103", "osu_running": True})
        m_open.assert_called_once_with("osu://dl/103")

        with mock.patch.object(main, "has_osu_protocol", return_value=True), \
             mock.patch.object(main, "is_osu_running", return_value=True), \
             mock.patch.object(main, "open_osu_uri", return_value=True) as m_open_fb:
            res_fb = self.api.open_osu_direct(0, 5441873)
        self.assertEqual(res_fb, {"ok": True, "uri": "osu://b/5441873", "osu_running": True})
        m_open_fb.assert_called_once_with("osu://b/5441873")

        with mock.patch.object(main, "has_osu_protocol", return_value=False):
            res_no_proto = self.api.open_osu_direct(103, 5441873)
        self.assertEqual(res_no_proto, {"ok": False, "error": "no_protocol"})

    def test_detect_osu_stable_exe_skips_lazer(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stable_dir = root / "osu!"
            stable_songs = stable_dir / "Songs"
            stable_songs.mkdir(parents=True)
            stable_exe = stable_dir / "osu!.exe"
            stable_exe.write_bytes(b"MZ")

            lazer_dir = root / "mygame"
            lazer_songs = lazer_dir / "Songs"
            lazer_songs.mkdir(parents=True)
            lazer_exe = lazer_dir / "osu!.exe"
            lazer_exe.write_bytes(b"MZ")
            (lazer_dir / "osu.Game.dll").write_bytes(b"MZ")

            self.assertFalse(paths._is_osu_lazer_dir(stable_dir))
            self.assertTrue(paths._is_osu_lazer_dir(lazer_dir))

            orig_is_file = Path.is_file

            def _scoped_is_file(p: Path) -> bool:
                try:
                    p.resolve().relative_to(root.resolve())
                except ValueError:
                    return False
                return orig_is_file(p)

            with mock.patch.object(paths, "_osu_dir_from_registry", return_value=None), \
                 mock.patch.dict(paths.os.environ, {}, clear=True), \
                 mock.patch.object(Path, "is_file", _scoped_is_file):
                self.assertEqual(paths.detect_osu_stable_exe(stable_songs), stable_exe)
                self.assertIsNone(paths.detect_osu_stable_exe(lazer_songs))


class TestPPCalculator(unittest.TestCase):
    _MINIMAL_OSU = (
        "osu file format v14\n\n"
        "[General]\nMode: 0\n\n"
        "[Metadata]\nTitle:Test\nArtist:Tester\nCreator:Mapper\nVersion:Insane\n"
        "BeatmapID:9001\nBeatmapSetID:900\n\n"
        "[Difficulty]\nHPDrainRate:5\nCircleSize:4\nOverallDifficulty:8\nApproachRate:9\n"
        "SliderMultiplier:1.8\nSliderTickRate:1\n\n"
        "[TimingPoints]\n0,300,4,2,0,100,1,0\n\n"
        "[HitObjects]\n"
        "100,120,0,1,0,0:0:0:0:\n"
        "260,160,150,1,0,0:0:0:0:\n"
        "400,260,300,1,0,0:0:0:0:\n"
        "180,320,450,1,0,0:0:0:0:\n"
        "340,120,600,1,0,0:0:0:0:\n"
        "120,220,750,1,0,0:0:0:0:\n"
        "280,300,900,1,0,0:0:0:0:\n"
        "420,140,1050,1,0,0:0:0:0:\n"
    )

    def test_normalize_mods(self):
        self.assertEqual(pp_calc.normalize_mods(["NM"]), ([], 0))
        self.assertEqual(pp_calc.normalize_mods("DTHD"), (["HD", "DT"], 8 + 64))
        self.assertEqual(pp_calc.normalize_mods(["DT", "HT", "DT"]), (["DT"], 64))
        self.assertEqual(pp_calc.normalize_mods(["HT", "DT"]), (["DT"], 64))
        self.assertEqual(pp_calc.normalize_mods(["DT", "HT"]), (["HT"], 256))
        self.assertEqual(pp_calc.normalize_mods(["HR", "EZ"]), (["EZ"], 2))
        self.assertEqual(pp_calc.normalize_mods(["EZ", "HR", "HD", "HD"]), (["HD", "HR"], 8 + 16))

    def test_calculate_set_from_local_songs_across_mods(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "appdata"
            songs_path = root / "Songs"
            data_path.mkdir()
            set_dir = songs_path / "900 Tester - Test"
            set_dir.mkdir(parents=True)
            (set_dir / "Tester - Test (Mapper) [Insane].osu").write_text(self._MINIMAL_OSU, encoding="utf-8")

            with mock.patch.object(pp_calc, "data_dir", return_value=data_path):
                calc = pp_calc.PPCalculator()
                set_obj = {
                    "id": 900,
                    "status": "ranked",
                    "diffs": [{"id": 9001, "v": "Insane", "m": 0, "sr": 5.0, "len": 120, "p": 42}],
                }

                results = {}
                for label, mods in [
                    ("NM", []),
                    ("HR", ["HR"]),
                    ("DT", ["DT"]),
                    ("HDDT", ["HD", "DT"]),
                    ("EZ", ["EZ"]),
                    ("HT", ["HT"]),
                ]:
                    norm, diffs = calc.calculate_set(set_obj, mods, songs_dir=songs_path)
                    self.assertEqual(len(diffs), 1)
                    d = diffs[0]
                    self.assertEqual(d["error"], "")
                    self.assertGreater(d["sr"], 0)
                    self.assertIsNotNone(d["pp"])
                    self.assertLessEqual(d["pp"]["95"], d["pp"]["98"])
                    self.assertLessEqual(d["pp"]["98"], d["pp"]["99"])
                    self.assertLessEqual(d["pp"]["99"], d["pp"]["100"])
                    results[label] = d

                self.assertEqual(results["NM"]["len"], 120)
                self.assertLess(results["DT"]["len"], 120)
                self.assertGreater(results["HT"]["len"], 120)
                self.assertNotEqual(results["DT"]["sr"], results["NM"]["sr"])
                self.assertGreater(results["DT"]["pp"]["100"], results["NM"]["pp"]["100"])
                self.assertGreater(results["HR"]["ar"], results["NM"]["ar"])
                self.assertLess(results["EZ"]["ar"], results["NM"]["ar"])
                self.assertEqual(results["NM"]["p"], 42)

    def test_fetch_public_osu_prefers_osu_direct_before_ppy_fallback(self):
        calc = pp_calc.PPCalculator()
        valid_bytes = self._MINIMAL_OSU.encode("utf-8")

        class _SimpleResp:
            def __init__(self, status_code: int, content: bytes = b""):
                self.status_code = status_code
                self.content = content
                self.headers = {}

        # Case 1: osu.direct succeeds -> osu.ppy.sh is never called
        called1: list[str] = []
        sess1 = mock.MagicMock()

        def get_direct_ok(url, **kwargs):
            called1.append(url)
            return _SimpleResp(200, valid_bytes)

        sess1.get.side_effect = get_direct_ok
        with mock.patch.object(pp_calc, "session", return_value=sess1), mock.patch.dict(
            pp_calc.LIMITERS, {"osu.direct": None, "osu.ppy.sh.osu": None}
        ):
            res1 = calc._fetch_public_osu(123)
        self.assertEqual(res1, valid_bytes)
        self.assertEqual(called1, ["https://osu.direct/api/osu/123"])

        # Case 2: osu.direct 404 -> falls back cleanly to osu.ppy.sh/osu/
        called2: list[str] = []
        sess2 = mock.MagicMock()

        def get_fallback(url, **kwargs):
            called2.append(url)
            if "osu.direct" in url:
                return _SimpleResp(404)
            return _SimpleResp(200, valid_bytes)

        sess2.get.side_effect = get_fallback
        with mock.patch.object(pp_calc, "session", return_value=sess2), mock.patch.dict(
            pp_calc.LIMITERS, {"osu.direct": None, "osu.ppy.sh.osu": None}
        ):
            res2 = calc._fetch_public_osu(123)
        self.assertEqual(res2, valid_bytes)
        self.assertEqual(called2, ["https://osu.direct/api/osu/123", "https://osu.ppy.sh/osu/123"])


class TestStyleCalc(unittest.TestCase):
    @staticmethod
    def _build_osu(objs: list[str], tps: str = "0,333.333,4,2,0,100,1,0", mode: int = 0, sm: float = 1.8) -> bytes:
        return (
            "osu file format v14\n\n"
            f"[General]\nMode: {mode}\n\n"
            "[Metadata]\nTitle:Test\nArtist:Tester\nCreator:Mapper\nVersion:Diff\n\n"
            f"[Difficulty]\nHPDrainRate:5\nCircleSize:4\nOverallDifficulty:8\nApproachRate:9\n"
            f"SliderMultiplier:{sm}\nSliderTickRate:1\n\n"
            f"[TimingPoints]\n{tps}\n\n"
            "[HitObjects]\n" + "\n".join(objs) + "\n"
        ).encode("utf-8")

    def test_archetypes_sum_to_100_and_dominate_correctly(self):
        jumps = [
            f"{100 + (i % 2) * 260 + ((i // 2) % 3) * 30},{80 + ((i * 73) % 240)},{int(round(i * 166.667))},1,0,0:0:0:0:"
            for i in range(120)
        ]
        aim_sl = []
        t = 0.0
        for i in range(100):
            x = 90 + (i % 2) * 230 + ((i // 2) % 3) * 35
            y = 90 + ((i * 79) % 200)
            if i % 4 == 3:
                x2 = min(470, max(40, x + (80 if x < 256 else -80)))
                aim_sl.append(f"{x},{y},{int(t)},2,0,L|{x2}:{y},1,80")
                t += 333.333
            else:
                aim_sl.append(f"{x},{y},{int(t)},1,0,0:0:0:0:")
                t += 166.667

        streams = [
            f"{int(256 + 120 * math.cos(i * 0.25))},{int(192 + 100 * math.sin(i * 0.25))},{int(round(i * 83.333))},1,0,0:0:0:0:"
            for i in range(240)
        ]

        tech_sl = []
        tps_tech = (
            "0,350,4,2,0,100,1,0\n2000,-50,4,2,0,100,0,0\n"
            "4000,-140,4,2,0,100,0,0\n6000,-40,4,2,0,100,0,0\n8000,-120,4,2,0,100,0,0"
        )
        t = 0.0
        for i in range(90):
            x1 = 80 + ((i * 137) % 340)
            y1 = 60 + ((i * 97) % 260)
            if i % 3 != 0:
                x2 = min(480, max(40, x1 + (110 if i % 2 == 0 else -110)))
                y2 = min(350, max(40, y1 + (90 if i % 4 < 2 else -90)))
                x3 = min(480, max(40, x1 + (-60 if i % 2 == 0 else 60)))
                tech_sl.append(f"{x1},{y1},{int(t)},2,0,B|{x2}:{y2}|{x3}:{min(350, y2 + 40)},{2 if i % 4 == 0 else 1},180")
                t += 233 if i % 5 == 0 else 175
            else:
                tech_sl.append(f"{x1},{y1},{int(t)},1,0,0:0:0:0:")
                t += 116 if i % 2 == 0 else 87

        rhythm_tech = []
        t = 0.0
        gaps = [83, 83, 250, 111, 111, 111, 167, 83, 250, 167, 83, 83, 83, 250]
        for i in range(140):
            x = 120 + ((i * 93) % 280)
            y = 90 + ((i * 67) % 210)
            rhythm_tech.append(f"{x},{y},{int(t)},1,0,0:0:0:0:")
            t += gaps[i % len(gaps)]

        hybrid = []
        t = 0.0
        for i in range(60):
            hybrid.append(f"{100 + (i % 2) * 240},{100 + ((i * 61) % 200)},{int(t)},1,0,0:0:0:0:")
            t += 166.667
        for i in range(120):
            hybrid.append(f"{int(256 + 110 * math.cos(i * 0.25))},{int(192 + 90 * math.sin(i * 0.25))},{int(t)},1,0,0:0:0:0:")
            t += 83.333

        for raw, exp_dom, idx, min_val in [
            (self._build_osu(jumps), "aim", 0, 60),
            (self._build_osu(aim_sl), "aim", 0, 60),
            (self._build_osu(streams), "stream", 1, 60),
            (self._build_osu(tech_sl, tps_tech, sm=2.4), "tech", 2, 50),
            (self._build_osu(rhythm_tech), "tech", 2, 45),
        ]:
            res = style_calc.analyze_osu_style(raw)
            self.assertIsNotNone(res)
            self.assertEqual(sum(res), 100)
            self.assertGreaterEqual(res[idx], min_val, msg=f"got {res} expected idx {idx} >= {min_val}")
            self.assertEqual(style_calc.dominant_style(*res), exp_dom, msg=f"got {res}")

        hyb = style_calc.analyze_osu_style(self._build_osu(hybrid))
        self.assertIsNotNone(hyb)
        self.assertEqual(sum(hyb), 100)
        self.assertGreaterEqual(hyb[0], 30)
        self.assertGreaterEqual(hyb[1], 35)
        self.assertLessEqual(hyb[2], 20)

    def test_non_osu_and_short_maps_return_none(self):
        short_objs = [f"{100 + i * 20},100,{i * 200},1,0,0:0:0:0:" for i in range(3)]
        self.assertIsNone(style_calc.analyze_osu_style(self._build_osu(short_objs)))
        taiko_objs = [f"256,192,{i * 150},1,0,0:0:0:0:" for i in range(20)]
        self.assertIsNone(style_calc.analyze_osu_style(self._build_osu(taiko_objs, mode=1)))
        self.assertIsNone(style_calc.analyze_osu_style(b"invalid"))

    def test_style_matches_and_cache_roundtrip(self):
        self.assertTrue(style_calc.style_matches(None, set()))
        self.assertFalse(style_calc.style_matches(None, {"aim"}))
        self.assertTrue(style_calc.style_matches([60, 25, 15], {"aim"}, 50))
        self.assertFalse(style_calc.style_matches([44, 36, 20], {"aim"}, 45))
        self.assertTrue(style_calc.style_matches([44, 42, 14], {"hybrid"}))
        self.assertFalse(style_calc.style_matches([70, 20, 10], {"hybrid"}))
        self.assertTrue(style_calc.style_matches([20, 65, 15], {"aim", "stream"}, 60))

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "styles_cache.json.gz"
            c = style_calc.StyleCache(p)
            c.put(1001, [70, 20, 10])
            c.absorb([{"id": 1, "diffs": [{"id": 1001, "st": [10, 80, 10]}, {"id": 1002, "st": [25, 25, 50]}]}])
            c.save(force=True)

            c2 = style_calc.StyleCache(p)
            self.assertEqual(c2.get(1001), [70, 20, 10])  # absorb did not overwrite
            self.assertEqual(c2.get(1002), [25, 25, 50])

    def test_player_archetype_and_classify_player_style(self):
        self.assertEqual(style_calc.player_archetype(60, 25, 15), "aim")
        self.assertEqual(style_calc.player_archetype(25, 58, 17), "stream")
        self.assertEqual(style_calc.player_archetype(25, 25, 50), "tech")
        self.assertEqual(style_calc.player_archetype(42, 40, 18), "aim_stream")
        self.assertEqual(style_calc.player_archetype(42, 24, 34), "aim_tech")
        self.assertEqual(style_calc.player_archetype(24, 42, 34), "stream_tech")
        self.assertEqual(style_calc.player_archetype(34, 33, 33), "allround")

        none_res = style_calc.classify_player_style([], 15)
        self.assertEqual(none_res["archetype"], "none")
        self.assertEqual(none_res["analyzed"], 0)
        self.assertEqual(none_res["total"], 15)

        # Sublinear log1p weighting prevents one map with 500 plays from drowning out many maps
        samples = [([80, 10, 10], math.log1p(500))] + [([15, 75, 10], math.log1p(20)) for _ in range(10)]
        agg = style_calc.classify_player_style(samples, 11)
        self.assertEqual(agg["analyzed"], 11)
        self.assertEqual(agg["stream"] + agg["aim"] + agg["tech"], 100)
        self.assertEqual(agg["archetype"], "stream")


class TestBrandingAndWebBundle(unittest.TestCase):
    def test_branding_constants_and_resource_dir(self):
        from core import paths

        self.assertEqual(paths.APP_AUTHOR, "bevzun")
        self.assertEqual(paths.APP_REPO_URL, "https://github.com/bevzun/osu-map-downloader")
        self.assertTrue(paths.APP_CHANGELOG_URLS["uk"].endswith("CHANGELOG.md"))
        self.assertTrue(paths.APP_CHANGELOG_URLS["en"].endswith("CHANGELOG.en.md"))
        self.assertTrue(paths.APP_CHANGELOG_URLS["ru"].endswith("CHANGELOG.ru.md"))
        self.assertIn("bevzun", paths.APP_COPYRIGHT)
        res = paths.resource_dir()
        self.assertTrue(res.is_dir())
        self.assertTrue((res / "data" / "default_list.json.gz").is_file())

    def test_build_web_bundle_and_roundtrip(self):
        import importlib.util
        import tools.build_web_bundle as wb

        html = wb.build_html()
        self.assertIn("<style>", html)
        self.assertIn("</style>", html)
        self.assertIn("<script>", html)
        self.assertNotIn('<link rel="stylesheet" href="style.css">', html)
        self.assertNotIn('<script src="i18n.js"></script>', html)
        self.assertNotIn('<script src="app.js"></script>', html)

        with tempfile.TemporaryDirectory() as tmp:
            mod_path = Path(tmp) / "_embedded_web.py"
            wb.write_embedded_module(mod_path)
            raw_code = mod_path.read_bytes()
            self.assertNotIn(b"window.I18N", raw_code)
            spec = importlib.util.spec_from_file_location("_test_embedded_web", mod_path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.assertEqual(mod.get_html(), html)


class TestCollections(unittest.TestCase):
    def test_collection_db_binary_roundtrip_and_multibyte_uleb128(self):
        from core import collections

        long_name = "Колекція_" + ("абвгд" * 35)  # > 127 bytes UTF-8 -> 2-byte ULEB128
        h1 = "a" * 32
        h2 = "b" * 32
        h3 = "0123456789abcdef" * 2
        cols = [(long_name, [h1, h2]), ("bevzun", [h3]), ("Empty", [])]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "collection.db"
            self.assertEqual(collections.read_collection_db(p), (collections.DEFAULT_DB_VERSION, []))
            collections.write_collection_db(p, 20250101, cols)
            ver, loaded = collections.read_collection_db(p)
            self.assertEqual(ver, 20250101)
            self.assertEqual(loaded, cols)

    def test_merge_collection_dedup_and_replace(self):
        from core import collections

        h1, h2, h3 = "a" * 32, "b" * 32, "c" * 32
        base = [("mrekk", [h1, h2])]
        merged, added, total = collections.merge_collection(base, "mrekk", [h2.upper(), h3, "bad_hash", h3], replace=False)
        self.assertEqual(added, 1)
        self.assertEqual(total, 3)
        self.assertEqual(merged[0], ("mrekk", [h1, h2, h3]))

        replaced, added_r, total_r = collections.merge_collection(merged, "mrekk", [h3], replace=True)
        self.assertEqual(added_r, 1)
        self.assertEqual(total_r, 1)
        self.assertEqual(replaced[0], ("mrekk", [h3]))

    def test_extract_hashes_folder_and_osz_filtering(self):
        import hashlib
        import zipfile
        from core import collections

        osu_easy = b"osu file format v14\n[Metadata]\nBeatmapID:101\nBeatmapSetID:10\nVersion:Easy\n[HitObjects]\n"
        osu_insane = b"osu file format v14\n[Metadata]\nBeatmapID:102\nBeatmapSetID:10\nVersion:Insane\n[HitObjects]\n"
        osu_osz = b"osu file format v14\n[Metadata]\nBeatmapID:201\nBeatmapSetID:20\nVersion:Extra\n[HitObjects]\n"
        osu_osz2 = b"osu file format v14\n[Metadata]\nBeatmapID:202\nBeatmapSetID:20\nVersion:Hard\n[HitObjects]\n"

        with tempfile.TemporaryDirectory() as tmp:
            songs_dir = Path(tmp) / "Songs"
            d10 = songs_dir / "10 Artist - Map"
            d10.mkdir(parents=True)
            (d10 / "easy.osu").write_bytes(osu_easy)
            (d10 / "insane.osu").write_bytes(osu_insane)

            with zipfile.ZipFile(songs_dir / "20 Artist - Two.osz", "w") as zf:
                zf.writestr("extra.osu", osu_osz)
                zf.writestr("hard.osu", osu_osz2)

            specs = {
                10: {"ids": {102}, "versions": {"insane"}},
                20: {"ids": set(), "versions": {"extra"}},
                99: {"ids": {999}, "versions": set()},
            }
            res_match = collections.extract_hashes_for_sets(songs_dir, specs, only_matching=True)
            self.assertEqual(res_match["sets_found"], 2)
            self.assertEqual(res_match["sets_missing"], 1)
            self.assertEqual(
                set(res_match["hashes"]),
                {hashlib.md5(osu_insane).hexdigest(), hashlib.md5(osu_osz).hexdigest()},
            )

            res_all = collections.extract_hashes_for_sets(songs_dir, specs, only_matching=False)
            self.assertEqual(len(res_all["hashes"]), 4)

    def test_update_osu_collection_backups_and_running_guard(self):
        from core import collections

        osu_a = b"osu file format v14\n[Metadata]\nBeatmapID:301\nBeatmapSetID:30\nVersion:Nomod\n"
        with tempfile.TemporaryDirectory() as tmp:
            osu_root = Path(tmp) / "osu!"
            songs_dir = osu_root / "Songs"
            d30 = songs_dir / "30 Artist - Song"
            d30.mkdir(parents=True)
            (d30 / "diff.osu").write_bytes(osu_a)
            db_path = osu_root / "collection.db"
            collections.write_collection_db(db_path, 20240101, [("Existing", ["f" * 32])])

            with mock.patch.object(collections, "is_osu_running", return_value=True):
                blocked = collections.update_osu_collection(songs_dir, "bevzun", {30: {"ids": {301}, "versions": set()}})
                self.assertEqual(blocked, {"ok": False, "error": "osu_running"})

            with mock.patch.object(collections, "is_osu_running", return_value=False):
                ok = collections.update_osu_collection(songs_dir, "bevzun", {30: {"ids": {301}, "versions": set()}})
                self.assertTrue(ok["ok"])
                self.assertEqual(ok["added"], 1)
                self.assertTrue((osu_root / "collection.db.orig.bak").is_file())
                self.assertTrue((osu_root / "collection.db.bak").is_file())
                ver, cols = collections.read_collection_db(db_path)
                self.assertEqual(ver, 20240101)
                self.assertEqual([c[0] for c in cols], ["Existing", "bevzun"])

    def test_api_collection_info_and_create(self):
        from core import collections

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "appdata"
            osu_root = root / "osu!"
            songs_path = osu_root / "Songs"
            data_path.mkdir()
            d50 = songs_path / "50 Test - Song"
            d50.mkdir(parents=True)
            osu_50 = b"osu file format v14\n[Metadata]\nBeatmapID:501\nBeatmapSetID:50\nVersion:Hard\n"
            (d50 / "hard.osu").write_bytes(osu_50)

            with mock.patch.dict("os.environ", {"APPDATA": str(data_path)}), \
                 mock.patch.object(main, "data_dir", return_value=data_path), \
                 mock.patch.object(main.Library, "load_default", lambda self: None), \
                 mock.patch.object(collections, "is_osu_running", return_value=False):
                api = main.Api()
                api._settings.set(songs_dir=str(songs_path))
                with api._lib.lock:
                    api._lib.source = {"kind": "player", "name": "Chocopafe"}
                    api._lib.sets = {50: _make_set(50, diffs=[_make_diff(501, 4.2, 120, version="Hard", plays=3)])}
                info = api.collection_info(_f())
                self.assertEqual(info["default_name"], "Chocopafe")
                self.assertEqual(info["have_matched_sets"], 1)
                self.assertFalse(info["osu_running"])

                api.set_auto_collection(True)
                self.assertTrue(api.init()["auto_collection"])

                created = api.create_collection("Chocopafe", _f(), scope="have_filtered", only_matching=True)
                self.assertTrue(created["ok"])
                self.assertEqual(created["total"], 1)
                self.assertTrue((osu_root / "collection.db").is_file())


class TestUpdater(unittest.TestCase):
    def test_parse_version_and_is_newer(self):
        from core import updater

        self.assertEqual(updater.parse_version("v0.3.0"), (0, 3, 0))
        self.assertEqual(updater.parse_version("0.10.2"), (0, 10, 2))
        self.assertEqual(updater.parse_version("bad"), (0,))
        self.assertTrue(updater.is_newer("v0.3.0", "0.2.0"))
        self.assertTrue(updater.is_newer("v0.10.0", "0.3.0"))
        self.assertFalse(updater.is_newer("v0.3.0", "0.3.0"))
        self.assertFalse(updater.is_newer("v0.2.9", "0.3.0"))
        self.assertTrue(updater.is_newer("1.0", "0.9.9"))

    def test_check_latest_release_sha256_and_untrusted_url(self):
        from core import updater

        digest_hex = "a" * 64
        body_hex = "b" * 64

        class _JsonResp:
            def __init__(self, code: int, js: dict):
                self.status_code = code
                self._js = js

            def json(self):
                return self._js

        # 1. Valid trusted release using asset digest
        sess1 = mock.MagicMock()
        sess1.get.return_value = _JsonResp(200, {
            "tag_name": "v9.9.9",
            "html_url": "https://github.com/bevzun/osu-map-downloader/releases/tag/v9.9.9",
            "body": "## Release\n- Added cool feature\n- Fixed bug",
            "assets": [{
                "name": "OsuMapDownloader-v9.9.9-win64.zip",
                "browser_download_url": "https://github.com/bevzun/osu-map-downloader/releases/download/v9.9.9/OsuMapDownloader-v9.9.9-win64.zip",
                "size": 1234567,
                "digest": f"sha256:{digest_hex}",
            }],
        })
        with mock.patch.object(updater, "session", return_value=sess1), \
             mock.patch.object(updater, "can_self_update", return_value=True):
            res = updater.check_latest_release("0.3.0")
        self.assertTrue(res["ok"])
        self.assertTrue(res["available"])
        self.assertEqual(res["version"], "9.9.9")
        self.assertEqual(res["sha256"], digest_hex)
        self.assertTrue(res["can_install"])
        self.assertIn("Added cool feature", res["summary"])

        # 2. Untrusted URL is rejected, body SHA-256 fallback tested when URL is trusted
        sess2 = mock.MagicMock()
        sess2.get.return_value = _JsonResp(200, {
            "tag_name": "v9.9.9",
            "html_url": "https://github.com/bevzun/osu-map-downloader/releases/tag/v9.9.9",
            "body": f"SHA-256: `{body_hex}`",
            "assets": [
                {
                    "name": "OsuMapDownloader-evil.zip",
                    "browser_download_url": "https://evil.example.com/OsuMapDownloader-evil.zip",
                    "size": 1234,
                },
                {
                    "name": "OsuMapDownloader-v9.9.9-win64.zip",
                    "browser_download_url": "https://github.com/bevzun/osu-map-downloader/releases/download/v9.9.9/OsuMapDownloader-v9.9.9-win64.zip",
                    "size": 2000000,
                },
            ],
        })
        with mock.patch.object(updater, "session", return_value=sess2):
            res2 = updater.check_latest_release("0.3.0")
        self.assertEqual(res2["asset_name"], "OsuMapDownloader-v9.9.9-win64.zip")
        self.assertEqual(res2["sha256"], body_hex)

    def test_start_install_hash_mismatch_and_valid_zip_apply(self):
        import hashlib
        import io
        import zipfile
        from core import updater

        fake_exe_bytes = b"MZ" + b"\x90" * 1_100_000
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("OsuMapDownloader.exe", fake_exe_bytes)
            zf.writestr("README.txt", b"Updated readme")
        zip_bytes = zip_buf.getvalue()
        good_sha = hashlib.sha256(zip_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "appdata"
            app_dir = root / "app"
            data_path.mkdir()
            app_dir.mkdir()
            target_exe = app_dir / "OsuMapDownloader.exe"
            target_exe.write_bytes(b"MZ" + b"0" * 100)

            def fake_get(url, **kwargs):
                return _FakeResponse(200, headers={"Content-Length": str(len(zip_bytes))}, chunks=[zip_bytes])

            fake_sess = mock.MagicMock()
            fake_sess.get.side_effect = fake_get

            # 1. Hash mismatch aborts cleanly
            u1 = updater.Updater()
            u1._info = {
                "ok": True,
                "available": True,
                "version": "9.9.9",
                "asset_name": "OsuMapDownloader-v9.9.9-win64.zip",
                "asset_url": f"{updater.ALLOWED_DOWNLOAD_PREFIX}v9.9.9/OsuMapDownloader-v9.9.9-win64.zip",
                "asset_size": len(zip_bytes),
                "sha256": "0" * 64,
                "can_install": True,
            }
            with mock.patch.object(updater, "data_dir", return_value=data_path), \
                 mock.patch.object(updater, "session", return_value=fake_sess):
                self.assertEqual(u1.start_install(target_exe=target_exe), {"ok": True})
                u1._thread.join(timeout=5)
            self.assertEqual(u1.status()["state"], "error")
            self.assertEqual(u1.status()["error"], "hash_mismatch")

            # 2. Valid ZIP stages exe, builds pure-GUI apply_update.vbs, strips NUITKA_* env, and invokes wscript.exe
            u2 = updater.Updater()
            u2._info = dict(u1._info, sha256=good_sha)
            exit_called = []
            with mock.patch.object(updater, "data_dir", return_value=data_path), \
                 mock.patch.object(updater, "session", return_value=fake_sess), \
                 mock.patch.dict("os.environ", {"NUITKA_ONEFILE_PARENT": "9999", "NUITKA_ONEFILE_DIRECTORY": "C:\\tmp"}), \
                 mock.patch("core.updater.subprocess.Popen") as m_popen:
                res = u2.start_install(on_ready_to_exit=lambda: exit_called.append(True), target_exe=target_exe)
                self.assertEqual(res, {"ok": True})
                u2._thread.join(timeout=5)

            self.assertEqual(u2.status()["state"], "applying")
            self.assertEqual(exit_called, [True])
            m_popen.assert_called_once()
            popen_args = m_popen.call_args.args[0]
            popen_kw = m_popen.call_args.kwargs
            self.assertEqual(popen_kw.get("stdin"), updater.subprocess.DEVNULL)
            self.assertEqual(popen_kw.get("stdout"), updater.subprocess.DEVNULL)
            self.assertEqual(popen_kw.get("stderr"), updater.subprocess.DEVNULL)
            self.assertEqual(popen_kw.get("cwd"), str(data_path / "updates"))
            child_env = popen_kw.get("env") or {}
            self.assertFalse(any(k.upper().startswith("NUITKA_") for k in child_env))
            if sys.platform == "win32":
                self.assertIn("wscript.exe", popen_args[0].lower())
                self.assertEqual(popen_args[1:3], ["//B", "//Nologo"])
                vbs_path = data_path / "updates" / "apply_update.vbs"
                self.assertTrue(vbs_path.is_file())
                vbs_txt = vbs_path.read_text("utf-16")
                self.assertIn("fso.CopyFile", vbs_txt)
                self.assertIn("WScript.Sleep 500", vbs_txt)
                self.assertIn("sh.Run", vbs_txt)
                self.assertIn(str(target_exe), vbs_txt)
            self.assertTrue((data_path / "updates" / "staged" / "OsuMapDownloader.exe").is_file())

    def test_apply_update_vbs_executes_without_hanging(self):
        if sys.platform != "win32":
            self.skipTest("Windows Script Host test")
        import subprocess
        import threading
        from core import updater

        wscript_exe = updater._find_wscript_exe()
        if not wscript_exe:
            self.skipTest("wscript.exe not available")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Probe WSH using a tiny .vbs (in restricted app-container sandboxes WSH fails loading HKCU settings)
            probe_vbs = root / "probe.vbs"
            probe_vbs.write_text("WScript.Quit 0\r\n", encoding="utf-16")
            cscript_exe = str(Path(wscript_exe).with_name("cscript.exe"))
            probe = subprocess.run(
                [cscript_exe, "//B", "//Nologo", str(probe_vbs)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if probe.returncode != 0:
                self.skipTest("Windows Script Host disabled/sandboxed in this environment")

            # Test Unicode (Cyrillic) + spaces path to mirror real Windows Desktop/OneDrive locations
            app_dir = root / "тест папка"
            updates_dir = root / "updates"
            staged_dir = updates_dir / "staged"
            app_dir.mkdir()
            staged_dir.mkdir(parents=True)

            marker = app_dir / "relaunched.txt"
            target_cmd = app_dir / "run_app.cmd"
            target_cmd.write_text("@echo off\r\necho old\r\n", encoding="utf-8")
            target_readme = app_dir / "README.txt"
            target_readme.write_text("old readme", encoding="utf-8")

            staged_cmd = staged_dir / "run_app.cmd"
            staged_cmd.write_text(f'@echo off\r\nchcp 65001 >nul\r\necho ok>"{marker}"\r\nexit\r\n', encoding="utf-8")
            staged_readme = staged_dir / "README.txt"
            staged_readme.write_text("new readme v0.4.5", encoding="utf-8")

            log_path = updates_dir / "last_update.log"
            apply_vbs = updates_dir / "apply_update.vbs"
            apply_vbs.write_text(
                updater.build_apply_vbs_script(
                    staged_cmd,
                    target_cmd,
                    staged_readme=staged_readme,
                    log_path=log_path,
                ),
                encoding="utf-16",
            )

            # Hold target_cmd open briefly so CopyFile must retry cleanly across WScript.Sleep 500, then release
            lock_fh = open(target_cmd, "rb")
            releaser = threading.Timer(0.6, lock_fh.close)
            releaser.start()
            try:
                proc = subprocess.Popen(
                    [wscript_exe, "//B", "//Nologo", str(apply_vbs)],
                    env=updater._clean_child_env(),
                    cwd=str(updates_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                    close_fds=True,
                )
                rc = proc.wait(timeout=10)
                self.assertEqual(rc, 0)
            finally:
                releaser.cancel()
                try:
                    lock_fh.close()
                except Exception:
                    pass

            for _ in range(30):
                if marker.is_file() and not staged_dir.exists() and not apply_vbs.exists():
                    break
                time.sleep(0.1)

            self.assertTrue(marker.is_file(), "Target app was not relaunched")
            self.assertEqual(target_readme.read_text("utf-8"), "new readme v0.4.5")
            self.assertFalse(staged_dir.exists())
            self.assertFalse(apply_vbs.exists())
            self.assertTrue(log_path.is_file())
            self.assertIn("moved=True", log_path.read_text("utf-16"))
            time.sleep(0.2)

    def test_dismiss_and_skip_version_banner_visibility(self):
        from core import updater

        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp) / "appdata"
            data_path.mkdir()
            with mock.patch.dict("os.environ", {"APPDATA": str(data_path)}), \
                 mock.patch.object(main, "data_dir", return_value=data_path), \
                 mock.patch.object(main.Library, "load_default", lambda self: None), \
                 mock.patch.object(updater.Updater, "check_async"):
                api = main.Api()
                api._updater._info = {
                    "ok": True, "available": True, "version": "0.4.0",
                    "tag": "v0.4.0", "url": "https://github.com/bevzun/osu-map-downloader/releases/tag/v0.4.0",
                    "summary": "New features", "can_install": False,
                }
                self.assertTrue(api.status()["update"]["banner_visible"])

                # Skip version 0.4.0 -> persists & hides banner
                api.dismiss_update(skip_version=True)
                self.assertEqual(api.init()["skipped_version"], "0.4.0")
                self.assertFalse(api.status()["update"]["banner_visible"])

                # Newer version 0.5.0 re-shows banner even when 0.4.0 was skipped
                api._updater._dismissed_session = False
                api._updater._info["version"] = "0.5.0"
                self.assertTrue(api.status()["update"]["banner_visible"])
                self.assertTrue(api.init()["changelog_url"].endswith("CHANGELOG.md"))

    def test_extract_changes_short_blocks_and_fallback(self):
        from core import updater

        body_with_blocks = (
            "<!-- short-uk -->\n"
            "- Додано функцію **Колекції osu!**\n"
            "- Виправлено візуальні баги\n"
            "<!-- /short-uk -->\n"
            "<!-- short-en -->\n"
            "- Added `osu! Collections` feature\n"
            "- Fixed UI visual bugs\n"
            "<!-- /short-en -->\n"
            "<!-- short-ru -->\n"
            "- Добавлен русский язык интерфейса\n"
            "- Исправлены визуальные баги\n"
            "<!-- /short-ru -->\n"
            "## Деталі\n- Довгий текст\n"
        )
        ch = updater.extract_changes(body_with_blocks)
        self.assertEqual(ch["uk"], ["Додано функцію Колекції osu!", "Виправлено візуальні баги"])
        self.assertEqual(ch["en"], ["Added osu! Collections feature", "Fixed UI visual bugs"])
        self.assertEqual(ch["ru"], ["Добавлен русский язык интерфейса", "Исправлены визуальные баги"])

        fallback_body = (
            "## Що нового\n"
            "- **Колекції osu!:** додано запис у collection.db\n"
            "  - підпункт пропускається\n"
            "- Виправлено обрізання плашок\n"
            "- SHA-256: `abc`\n"
            "### English Summary\n"
            "- Added osu! collections support\n"
            "- Fixed visual clipping bugs\n"
        )
        ch2 = updater.extract_changes(fallback_body)
        self.assertEqual(ch2["uk"], ["Колекції osu!: додано запис у collection.db", "Виправлено обрізання плашок"])
        self.assertEqual(ch2["en"], ["Added osu! collections support", "Fixed visual clipping bugs"])
        self.assertEqual(ch2["ru"], [])

        three_lang_body = (
            "## Що нового (v0.3.3)\n"
            "- Український пункт змін\n"
            "## Что нового (v0.3.3)\n"
            "- Русский пункт изменений\n"
            "### English Summary\n"
            "- English changelog item\n"
        )
        ch3 = updater.extract_changes(three_lang_body)
        self.assertEqual(ch3["uk"], ["Український пункт змін"])
        self.assertEqual(ch3["ru"], ["Русский пункт изменений"])
        self.assertEqual(ch3["en"], ["English changelog item"])

        uk_only_body = "## Що нового\n- Тільки український опис\n"
        ch4 = updater.extract_changes(uk_only_body)
        self.assertEqual(ch4["uk"], ["Тільки український опис"])
        self.assertEqual(ch4["en"], [])
        self.assertEqual(ch4["ru"], [])


class TestLocalLibrary(unittest.TestCase):
    @staticmethod
    def _osu_str(text: str) -> bytes:
        if not text:
            return b"\x00"
        raw = text.encode("utf-8")
        out = bytearray([0x0B])
        n = len(raw)
        while True:
            b = n & 0x7F
            n >>= 7
            out.append(b | (0x80 if n else 0))
            if not n:
                break
        out += raw
        return bytes(out)

    @classmethod
    def _build_osu_db(cls, db_version: int, star_tag: int, entries: list[dict]) -> bytes:
        buf = bytearray()
        buf += struct.pack("<ii", db_version, len(entries))
        buf += struct.pack("<Bq", 1, 0)
        buf += cls._osu_str("player")
        buf += struct.pack("<i", len(entries))
        for ent in entries:
            rec = bytearray()
            for k in ("artist", "artist", "title", "title", "creator", "v"):
                rec += cls._osu_str(ent.get(k, ""))
            rec += cls._osu_str("audio.mp3")
            rec += cls._osu_str(ent.get("md5", "0" * 32))
            rec += cls._osu_str(ent.get("osu_file", "map.osu"))
            rec += struct.pack("<BHHHq", ent.get("status_byte", 4), 10, 5, 1, 0)
            rec += struct.pack("<ffffd", 5.0, 4.0, 8.0, 9.0, 1.4)
            mode = int(ent.get("m", 0))
            sr_val = float(ent.get("sr", 4.5))
            for m_idx in range(4):
                if m_idx == mode:
                    rec += struct.pack("<i", 1)
                    rec += struct.pack("<BiB", 0x08, 0, star_tag)
                    rec += struct.pack("<f" if star_tag == 0x0C else "<d", sr_val)
                else:
                    rec += struct.pack("<i", 0)
            rec += struct.pack("<iiii", 100, int(ent.get("len", 120)) * 1000, 30000, 0)
            rec += struct.pack("<iii", int(ent.get("bid", 1)), int(ent.get("sid", 1)), 0)
            rec += b"\x09\x09\x09\x09" + struct.pack("<hf", 0, 0.7) + struct.pack("<B", mode)
            rec += cls._osu_str("") + cls._osu_str("") + struct.pack("<h", 0) + cls._osu_str("")
            rec += struct.pack("<BqB", 0, int(ent.get("last_played", 123456)), 0)
            rec += cls._osu_str(ent.get("folder", ""))
            rec += b"\x00" * (8 + 5 + 4 + 1)
            if db_version < 20191106:
                buf += struct.pack("<i", len(rec))
            buf += rec
        return bytes(buf)

    def test_parse_osu_db_float64_and_float32_formats(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sample = [{
                "sid": 555,
                "bid": 5551,
                "artist": "TestArtist",
                "title": "TestSong",
                "creator": "TestMapper",
                "v": "Insane",
                "m": 0,
                "sr": 5.25,
                "len": 150,
                "status_byte": 4,
                "last_played": 999000,
                "folder": "555 TestArtist - TestSong",
                "osu_file": "insane.osu",
                "md5": "abc123",
            }]
            p64 = root / "osu_old.db"
            p64.write_bytes(self._build_osu_db(20240101, 0x0D, sample))
            res64 = local_library.parse_osu_db(p64)
            self.assertEqual(len(res64), 1)
            self.assertEqual(res64[0]["sid"], 555)
            self.assertEqual(res64[0]["bid"], 5551)
            self.assertEqual(res64[0]["title"], "TestSong")
            self.assertEqual(res64[0]["sr"], 5.25)
            self.assertEqual(res64[0]["len"], 150)
            self.assertEqual(res64[0]["status"], "ranked")
            self.assertEqual(res64[0]["last_played"], 999000)

            p32 = root / "osu_2025.db"
            p32.write_bytes(self._build_osu_db(20250107, 0x0C, sample))
            res32 = local_library.parse_osu_db(p32)
            self.assertEqual(len(res32), 1)
            self.assertAlmostEqual(res32[0]["sr"], 5.25, places=2)
            self.assertEqual(res32[0]["folder"], "555 TestArtist - TestSong")

    def test_scan_local_sets_combines_osu_db_folders_and_osz(self):
        with tempfile.TemporaryDirectory() as td:
            osu_dir = Path(td)
            songs_dir = osu_dir / "Songs"
            songs_dir.mkdir()
            # 1. Folder present in osu!.db
            (songs_dir / "555 TestArtist - TestSong").mkdir()
            (osu_dir / "osu!.db").write_bytes(self._build_osu_db(20250107, 0x0C, [{
                "sid": 555,
                "bid": 5551,
                "artist": "TestArtist",
                "title": "TestSong",
                "creator": "TestMapper",
                "v": "Insane",
                "m": 0,
                "sr": 5.5,
                "len": 200,
                "status_byte": 7,  # loved
                "last_played": 42000,
                "folder": "555 TestArtist - TestSong",
                "osu_file": "insane.osu",
            }]))
            # 2. Unindexed unsubmitted folder without BeatmapSetID
            unindexed = songs_dir / "Unranked Practice"
            unindexed.mkdir()
            (unindexed / "p.osu").write_text(
                "osu file format v14\n[General]\nMode: 0\n[Metadata]\nTitle:CustomPrac\nArtist:A\nCreator:M\nVersion:Hard\nBeatmapID:0\nBeatmapSetID:-1\n",
                encoding="utf-8",
            )
            # 3. Freshly downloaded .osz not yet imported into osu!.db
            (songs_dir / "777 Imported Soon.osz").write_bytes(b"PK\x03\x04")
            src_sets = {
                777: {
                    "id": 777,
                    "artist": "SrcArtist",
                    "title": "SrcOsz",
                    "creator": "SrcMapper",
                    "status": "ranked",
                    "video": True,
                    "plays": 99,
                    "diffs": [_make_diff(7771, 6.1, 140, plays=99)],
                }
            }

            local_sets = local_library.scan_local_sets(songs_dir, source_sets=src_sets)
            self.assertIn(555, local_sets)
            self.assertEqual(local_sets[555]["status"], "loved")
            self.assertEqual(local_sets[555]["last_played"], 42000)
            self.assertIn(777, local_sets)
            self.assertEqual(local_sets[777]["title"], "SrcOsz")
            self.assertEqual(local_sets[777]["plays"], 0)
            unsub_keys = [k for k in local_sets if k < 0]
            self.assertEqual(len(unsub_keys), 1)
            self.assertEqual(local_sets[unsub_keys[0]]["title"], "CustomPrac")


if __name__ == "__main__":
    unittest.main()
