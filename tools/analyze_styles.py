"""Pre-computes approximate playstyle triples [aim, stream, tech] for osu!standard diffs in default_list.json.gz.

Resumable: progress is cached in tools/.cache/styles.jsonl.
Usage:
    python tools/analyze_styles.py [--songs PATH] [--limit N] [--workers 3] [--snapshot-only]
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

from core.library import read_json_gz, write_json_gz  # noqa: E402
from core.pp_calc import PPCalculator  # noqa: E402
from core.style_calc import analyze_osu_style, style_dict  # noqa: E402

CACHE = ROOT / "tools" / ".cache"
CACHE.mkdir(parents=True, exist_ok=True)
STYLE_CACHE_PATH = CACHE / "styles.jsonl"


def load_style_jsonl(path: Path) -> dict[int, list[int] | None]:
    out: dict[int, list[int] | None] = {}
    if path.exists():
        for line in path.read_text("utf-8").splitlines():
            if not line.strip():
                continue
            js = json.loads(line)
            bid = int(js["k"])
            val = js.get("v")
            sd = style_dict(val)
            out[bid] = [sd["aim"], sd["stream"], sd["tech"]] if sd is not None else None
    return out


def index_songs_dir(songs_dir: str | None) -> dict[int, list[Path]]:
    mapping: dict[int, list[Path]] = {}
    if not songs_dir:
        return mapping
    root = Path(songs_dir)
    if not root.is_dir():
        return mapping
    rx = re.compile(r"^(\d+)(?:\s|$)")
    try:
        with os.scandir(root) as it:
            for e in it:
                if e.is_dir():
                    m = rx.match(e.name)
                    if m:
                        mapping.setdefault(int(m.group(1)), []).append(Path(e.path))
    except OSError:
        pass
    return mapping


def main():
    default_path = str(ROOT / "app" / "data" / "default_list.json.gz")
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", default=default_path)
    ap.add_argument("--out", default=default_path)
    ap.add_argument("--songs", default="", help="optional osu! Songs folder to read local .osu files first")
    ap.add_argument("--limit", type=int, default=-1, help="max uncached osu! diffs to analyze (-1 for all)")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--snapshot-only", action="store_true", help="only apply tools/.cache/styles.jsonl without fetching")
    args = ap.parse_args()

    js = read_json_gz(Path(args.inp))
    sets = js.get("sets") or []
    cached = load_style_jsonl(STYLE_CACHE_PATH)

    # Seed from already-baked values if any
    for s in sets:
        for d in s.get("diffs") or []:
            bid = d.get("id")
            if bid and d.get("st") and int(bid) not in cached:
                sd = style_dict(d["st"])
                if sd is not None:
                    cached[int(bid)] = [sd["aim"], sd["stream"], sd["tech"]]

    todo: list[tuple[int, int, str]] = []
    seen: set[int] = set()
    for s in sets:
        sid = int(s["id"])
        for d in s.get("diffs") or []:
            bid = d.get("id")
            if d.get("m") == 0 and bid:
                ibid = int(bid)
                if ibid not in cached and ibid not in seen:
                    seen.add(ibid)
                    todo.append((sid, ibid, d.get("v", "")))

    if args.limit >= 0:
        todo = todo[: args.limit]

    if not args.snapshot_only and todo:
        print(f"styles cached: {len(cached)}, to analyze: {len(todo)}")
        set_dirs_by_id = index_songs_dir(args.songs)
        pp = PPCalculator()
        q: queue.Queue[tuple[int, int, str]] = queue.Queue()
        for item in todo:
            q.put(item)

        lock = threading.Lock()
        done = [0]
        ok_count = [0]
        t0 = time.time()

        def worker():
            while True:
                try:
                    sid, bid, ver = q.get_nowait()
                except queue.Empty:
                    return
                raw = None
                if sid in set_dirs_by_id:
                    raw = pp.find_in_set_dirs(set_dirs_by_id[sid], bid, ver)
                if raw is None:
                    raw = pp._fetch_public_osu(bid)
                triple = analyze_osu_style(raw) if raw is not None else None
                with lock:
                    with STYLE_CACHE_PATH.open("a", encoding="utf-8") as f:
                        f.write(json.dumps({"k": bid, "v": triple}) + "\n")
                    cached[bid] = triple
                    done[0] += 1
                    if triple is not None:
                        ok_count[0] += 1
                    if done[0] % 50 == 0:
                        el = max(0.1, time.time() - t0)
                        print(
                            f"  styles {done[0]}/{len(todo)} (ok={ok_count[0]})  {done[0] / el * 60:.0f}/min",
                            flush=True,
                        )

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, args.workers))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    else:
        print(f"styles cached: {len(cached)}, snapshot_only={args.snapshot_only}")

    baked = 0
    for s in sets:
        for d in s.get("diffs") or []:
            bid = d.get("id")
            if d.get("m") == 0 and bid:
                val = cached.get(int(bid))
                if val is not None:
                    d["st"] = val
                    baked += 1

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_json_gz(out_path, js)
    print(f"written {len(sets)} sets ({baked} osu! diffs with styles) -> {out_path}")


if __name__ == "__main__":
    main()
