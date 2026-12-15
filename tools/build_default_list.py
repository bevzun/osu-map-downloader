"""Builds app/data/default_list.json.gz (the bundled "author's maps" list) without an osu! API key.

Input:  most_played.csv (beatmapset_id,playcount,...) and optionally the old _played.log
        (gives real download sizes for ~6000 sets, so we don't need extra requests for them).
Output: compact gz JSON with full metadata for every set (all difficulties, modes, stars, length,
        status, video) fetched from osu.direct, plus sizes and a fitted size model.

Resumable: progress is cached in tools/.cache/. Run:
    python tools/build_default_list.py --csv D:/osu_maps/most_played.csv --log D:/osu_maps/_played.log --name "nick"
"""
from __future__ import annotations

import argparse
import csv
import json
import queue
import re
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

from core.library import MB, fetch_meta_mirror, fetch_size, normalize_set, write_json_gz  # noqa: E402
from core.osu_api import OsuApi  # noqa: E402

CACHE = ROOT / "tools" / ".cache"
CACHE.mkdir(parents=True, exist_ok=True)
META_CACHE = CACHE / "meta.jsonl"
SIZE_CACHE = CACHE / "sizes.jsonl"


def load_jsonl(p: Path) -> dict:
    out = {}
    if p.exists():
        for line in p.read_text("utf-8").splitlines():
            if line.strip():
                js = json.loads(line)
                out[int(js["k"])] = js["v"]
    return out


def load_key_file(path: str | None) -> OsuApi | None:
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Key file not found: {p}")
    kv = {}
    for line in p.read_text("utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.strip().split("=", 1)
            kv[k.strip()] = v.strip()
    cid, sec = kv.get("OSU_CLIENT_ID", ""), kv.get("OSU_CLIENT_SECRET", "")
    if not cid or not sec:
        raise ValueError("Missing OSU_CLIENT_ID or OSU_CLIENT_SECRET in key file")
    api = OsuApi(cid, sec)
    api.check()
    return api


def fit_model(points):
    """Least squares size = base + per_sec * len over (len, size) pairs without video."""
    n = len(points)
    if n < 50:
        return None
    sx = sum(p[0] for p in points); sy = sum(p[1] for p in points)
    sxx = sum(p[0] ** 2 for p in points); sxy = sum(p[0] * p[1] for p in points)
    denom = n * sxx - sx * sx
    if denom == 0:
        return None
    k = (n * sxy - sx * sy) / denom
    b = (sy - k * sx) / n
    return max(0.3 * MB, b), max(0.005 * MB, k)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    ap.add_argument("--log")
    ap.add_argument("--name", default="")
    ap.add_argument("--out", default=str(ROOT / "app" / "data" / "default_list.json.gz"))
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--key-file", help="optional KEY=VAL file with OSU_CLIENT_ID/OSU_CLIENT_SECRET for dual-source fetching")
    ap.add_argument("--max-head-sizes", type=int, default=60,
                    help="max sets to HEAD-measure for video size calibration (-1 for all, 0 to skip)")
    ap.add_argument("--no-sizes", action="store_true", help="skip HEAD requests for sets without known size")
    ap.add_argument("--snapshot-only", action="store_true", help="skip fetching and build output from current cache only")
    a = ap.parse_args()

    plays: dict[int, int] = {}
    with open(a.csv, encoding="utf-8-sig") as f:
        for row in csv.reader(f):
            if row and row[0].strip().isdigit():
                sid = int(row[0])
                plays[sid] = plays.get(sid, 0) + (int(row[1]) if len(row) > 1 and row[1].strip().isdigit() else 0)
    print(f"sets in csv: {len(plays)}")

    log_sizes: dict[int, int] = {}
    if a.log and Path(a.log).exists():
        rx = re.compile(r" OK\s+(\d+) \[[^\]]+\] ([\d.,]+) MB")
        for line in Path(a.log).read_text("utf-8", errors="replace").splitlines():
            m = rx.search(line)
            if m:
                log_sizes[int(m.group(1))] = int(float(m.group(2).replace(",", ".")) * MB)
        print(f"sizes from log: {len(log_sizes)}")

    meta = load_jsonl(META_CACHE)
    todo = [sid for sid in plays if sid not in meta or meta[sid] == "retry"]

    if not a.snapshot_only and todo:
        api = load_key_file(a.key_file)
        rate = 155 if api else 95
        print(f"metadata cached: {len(meta)}, to fetch: {len(todo)} (~{len(todo) / rate:.0f} min, api={'on' if api else 'off'})")
        q: queue.Queue[int] = queue.Queue()
        for sid in todo:
            q.put(sid)
        lock = threading.Lock()
        done = [0]
        t0 = time.time()

        def worker(use_api: bool):
            while True:
                try:
                    sid = q.get_nowait()
                except queue.Empty:
                    return
                res = "retry"
                for attempt in range(4):
                    if use_api and api is not None:
                        try:
                            js = api.beatmapset(sid)
                            res = normalize_set(js) if js else None
                        except Exception:
                            res = "retry"
                    else:
                        res = fetch_meta_mirror(sid)
                    if res != "retry":
                        break
                    time.sleep(3 + attempt * 5)
                with lock:
                    with META_CACHE.open("a", encoding="utf-8") as f:
                        f.write(json.dumps({"k": sid, "v": res if res != "retry" else "retry"}, ensure_ascii=False) + "\n")
                    meta[sid] = res
                    done[0] += 1
                    if done[0] % 50 == 0:
                        el = max(0.1, time.time() - t0)
                        print(f"  meta {done[0]}/{len(todo)}  {done[0] / el * 60:.0f}/min", flush=True)

        threads = [threading.Thread(target=worker, args=(False,), daemon=True) for _ in range(a.workers)]
        if api is not None:
            threads.append(threading.Thread(target=worker, args=(True,), daemon=True))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    else:
        print(f"metadata cached: {len(meta)}, snapshot_only={a.snapshot_only}")

    sizes = load_jsonl(SIZE_CACHE)
    sets = []
    for sid, pc in plays.items():
        m = meta.get(sid)
        if not isinstance(m, dict):
            continue
        s = dict(m, plays=pc, size=None, size_nv=None)
        if sid in log_sizes:
            s["size"] = log_sizes[sid]
            if not s["video"]:
                s["size_nv"] = log_sizes[sid]
        if sid in sizes:
            v, nv = sizes[sid]
            s["size"] = s["size"] or v
            s["size_nv"] = s["size_nv"] or nv
        sets.append(s)

    if not a.snapshot_only and not a.no_sizes and a.max_head_sizes != 0:
        if a.max_head_sizes < 0:
            need = [s for s in sets if s["size_nv"] is None]
        else:
            vid_need = [s for s in sets if s["video"] and s["size"] and s["size_nv"] is None]
            other_need = [s for s in sets if not (s["video"] and s["size"]) and s["size_nv"] is None]
            need = (vid_need + other_need)[:a.max_head_sizes]
        if need:
            print(f"measuring sizes (HEAD) for {len(need)} sets (~{len(need) / 95:.1f} min)")
            for i, s in enumerate(need, 1):
                nv = fetch_size(s["id"], False)
                v = fetch_size(s["id"], True) if (s["video"] and s["size"] is None) else None
                if not s["video"]:
                    v = v or nv
                s["size"] = s["size"] or v
                s["size_nv"] = s["size_nv"] or nv
                with SIZE_CACHE.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"k": s["id"], "v": [s["size"], s["size_nv"]]}) + "\n")
                if i % 20 == 0:
                    print(f"  size {i}/{len(need)}", flush=True)

    pts = [(max(d["len"] for d in s["diffs"]), s["size_nv"]) for s in sets
           if s["size_nv"] and s["diffs"] and not s["video"]]
    model = {"base": 1.6 * MB, "per_sec": 0.030 * MB, "video_per_sec": 0.110 * MB}
    fit = fit_model(pts)
    if fit:
        model["base"], model["per_sec"] = fit
    vids = [(max(d["len"] for d in s["diffs"]), s["size"] - s["size_nv"]) for s in sets
            if s["video"] and s["size"] and s["size_nv"] and s["size"] > s["size_nv"] and s["diffs"]]
    if len(vids) >= 10:
        model["video_per_sec"] = sum(v for _, v in vids) / max(1, sum(l for l, _ in vids))
    print("size model:", {k: round(v / MB, 4) for k, v in model.items()}, "MB")

    sets.sort(key=lambda s: -s["plays"])
    out = {"version": 1, "name": a.name, "generated": time.strftime("%Y-%m-%d"), "size_model": model, "sets": sets}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    write_json_gz(Path(a.out), out)
    missing = [sid for sid in plays if not isinstance(meta.get(sid), dict)]
    print(f"written {len(sets)} sets -> {a.out}  ({Path(a.out).stat().st_size / 1024:.0f} KB); no metadata for {len(missing)}")


if __name__ == "__main__":
    main()
