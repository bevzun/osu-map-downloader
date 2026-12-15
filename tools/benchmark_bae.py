"""Deterministic benchmark comparing legacy style_calc vs BAE v2 feature extraction and SQLite cache."""
from __future__ import annotations

import argparse
import math
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

from core.analysis_store import AnalysisStore  # noqa: E402
from core.beatmap_features import ANALYZER_VERSION, extract_beatmap_features  # noqa: E402
from core.style_calc import analyze_osu_style  # noqa: E402


def _pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 1e-12 or dy <= 1e-12:
        return 0.0
    return round(num / (dx * dy), 4)


def _pct(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * p))))
    return sorted_vals[idx]


def collect_sample_files(songs_dir: Path, limit: int) -> tuple[int, list[Path]]:
    if not songs_dir.is_dir():
        return 0, []
    set_dirs = sorted(
        (Path(e.path) for e in os.scandir(songs_dir) if e.is_dir()),
        key=lambda p: p.name.lower(),
    )
    # Deterministically stride across sorted song folders for broader variety, 1-2 .osu per folder
    stride = max(1, len(set_dirs) // max(1, limit))
    picked_dirs = set_dirs[::stride]
    if len(picked_dirs) < limit:
        picked_dirs = set_dirs

    scanned = 0
    chosen: list[Path] = []
    for d in picked_dirs:
        try:
            osu_files = sorted(
                (Path(e.path) for e in os.scandir(d) if e.is_file() and e.name.lower().endswith(".osu")),
                key=lambda p: p.name.lower(),
            )
        except OSError:
            continue
        for fp in osu_files[:2]:
            scanned += 1
            chosen.append(fp)
            if len(chosen) >= limit:
                return scanned, chosen
    return scanned, chosen


def run_benchmark(songs_dir: Path, limit: int) -> dict:
    scanned, files = collect_sample_files(songs_dir, limit)
    legacy_times: list[float] = []
    bae_nm_times: list[float] = []
    bae_mod_times: list[float] = []

    legacy_pairs: list[tuple[list[int], dict]] = []
    records_nm: list[dict] = []
    skipped = 0

    for idx, fp in enumerate(files):
        try:
            raw = fp.read_bytes()
        except OSError:
            skipped += 1
            continue

        t0 = time.perf_counter()
        leg = analyze_osu_style(raw)
        t1 = time.perf_counter()

        t2 = time.perf_counter()
        rec_nm = extract_beatmap_features(raw, difficulty_id=idx + 1, set_id=(idx // 2) + 1, mods="NM")
        t3 = time.perf_counter()

        if leg is None or rec_nm is None:
            skipped += 1
            continue

        legacy_times.append((t1 - t0) * 1000.0)
        bae_nm_times.append((t3 - t2) * 1000.0)
        legacy_pairs.append((leg, rec_nm))
        records_nm.append(rec_nm)

        # Measure mod-aware extraction overhead on every 3rd map (DT and HR)
        if len(records_nm) % 3 == 0:
            tm0 = time.perf_counter()
            extract_beatmap_features(raw, difficulty_id=idx + 1, set_id=(idx // 2) + 1, mods=["DT"])
            extract_beatmap_features(raw, difficulty_id=idx + 1, set_id=(idx // 2) + 1, mods=["HR"])
            tm1 = time.perf_counter()
            bae_mod_times.append(((tm1 - tm0) * 1000.0) / 2.0)

    # SQLite batch write & single-key warm read benchmark
    cache_stats = {}
    with tempfile.TemporaryDirectory(prefix="bae_bench_") as tmp:
        store = AnalysisStore(Path(tmp) / "bench.sqlite")
        tw0 = time.perf_counter()
        store.put_many(records_nm)
        tw1 = time.perf_counter()

        tr0 = time.perf_counter()
        hits = 0
        for r in records_nm:
            got = store.get(r["difficulty_id"], r["content_revision"], mods="NM", analyzer_version=ANALYZER_VERSION)
            if got is not None:
                hits += 1
        tr1 = time.perf_counter()
        st = store.stats()
        n_ok = max(1, len(records_nm))
        cache_stats = {
            "rows": st["current_version_rows"],
            "hits": hits,
            "write_total_ms": round((tw1 - tw0) * 1000.0, 2),
            "write_per_map_ms": round(((tw1 - tw0) * 1000.0) / n_ok, 3),
            "read_total_ms": round((tr1 - tr0) * 1000.0, 2),
            "read_per_map_ms": round(((tr1 - tr0) * 1000.0) / n_ok, 3),
            "db_kb": round(st["db_bytes"] / 1024.0, 2),
            "kb_per_map": round((st["db_bytes"] / 1024.0) / n_ok, 2),
        }

    leg_sorted = sorted(legacy_times)
    bae_sorted = sorted(bae_nm_times)
    mod_sorted = sorted(bae_mod_times)

    # Correlations vs legacy style dimensions
    leg_aim = [float(l[0]) for l, _r in legacy_pairs]
    leg_str = [float(l[1]) for l, _r in legacy_pairs]
    leg_tech = [float(l[2]) for l, _r in legacy_pairs]

    bae_jump = [float(r["features"]["jump_density"]) for _l, r in legacy_pairs]
    bae_stream = [float(r["features"]["stream_density"]) + 0.45 * float(r["features"]["burst_density"]) for _l, r in legacy_pairs]
    bae_tech = [float(r["features"]["odd_snap_ratio"]) + float(r["features"]["complex_slider_ratio"]) for _l, r in legacy_pairs]

    srs = [float(r["attributes"]["stars"]) for r in records_nm]
    jumps = [int(r["patterns"]["jumps"]) for r in records_nm]
    streams = [int(r["patterns"]["streams"]) for r in records_nm]
    bursts = [int(r["patterns"]["bursts"]) for r in records_nm]

    return {
        "songs_dir": str(songs_dir),
        "scanned_files": scanned,
        "attempted": len(files),
        "analyzed": len(records_nm),
        "skipped_non_osu_or_short": skipped,
        "sr_min": round(min(srs), 2) if srs else 0.0,
        "sr_max": round(max(srs), 2) if srs else 0.0,
        "sr_median": round(statistics.median(srs), 2) if srs else 0.0,
        "legacy_runtime": {
            "total_s": round(sum(legacy_times) / 1000.0, 3),
            "mean_ms": round(statistics.fmean(legacy_times), 2) if legacy_times else 0.0,
            "median_ms": round(statistics.median(legacy_times), 2) if legacy_times else 0.0,
            "p95_ms": round(_pct(leg_sorted, 0.95), 2),
        },
        "bae_cold_nm_runtime": {
            "total_s": round(sum(bae_nm_times) / 1000.0, 3),
            "mean_ms": round(statistics.fmean(bae_nm_times), 2) if bae_nm_times else 0.0,
            "median_ms": round(statistics.median(bae_nm_times), 2) if bae_nm_times else 0.0,
            "p95_ms": round(_pct(bae_sorted, 0.95), 2),
        },
        "bae_mod_pass_runtime": {
            "samples": len(bae_mod_times),
            "mean_ms": round(statistics.fmean(mod_sorted), 2) if mod_sorted else 0.0,
            "median_ms": round(statistics.median(mod_sorted), 2) if mod_sorted else 0.0,
        },
        "sqlite_cache": cache_stats,
        "legacy_correlations_r": {
            "aim_vs_jump_density": _pearson(leg_aim, bae_jump),
            "stream_vs_stream_burst_density": _pearson(leg_str, bae_stream),
            "tech_vs_odd_plus_csl": _pearson(leg_tech, bae_tech),
        },
        "pattern_summary": {
            "avg_jumps": round(statistics.fmean(jumps), 1) if jumps else 0.0,
            "avg_bursts": round(statistics.fmean(bursts), 1) if bursts else 0.0,
            "avg_streams": round(statistics.fmean(streams), 1) if streams else 0.0,
        },
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--songs", default=r"C:\Users\bevzu\AppData\Local\osu!\Songs")
    ap.add_argument("--limit", type=int, default=150)
    args = ap.parse_args()

    res = run_benchmark(Path(args.songs), args.limit)
    import json
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
