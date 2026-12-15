"""Pre-bake compact NM BAE filter tags ('bf': [bpm, ar, mask]) into app/data/default_list.json.gz."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
sys.path.insert(0, str(APP))

from core.analysis_store import AnalysisStore  # noqa: E402
from core.beatmap_features import ANALYZER_VERSION, pack_bae_filter  # noqa: E402
from core.library import read_json_gz, write_json_gz  # noqa: E402
from core.paths import data_dir  # noqa: E402


def bake() -> dict:
    list_path = APP / "data" / "default_list.json.gz"
    if not list_path.is_file():
        raise FileNotFoundError(f"Missing {list_path}")
    db_path = data_dir() / "analysis_v2.sqlite"
    if not db_path.is_file():
        raise FileNotFoundError(f"Missing {db_path}")

    old_size = list_path.stat().st_size
    js = read_json_gz(list_path)
    sets = js.get("sets") or []
    osu_bids = [
        int(d["id"])
        for s in sets
        for d in s.get("diffs") or []
        if d.get("m") == 0 and d.get("id")
    ]

    store = AnalysisStore(db_path)
    recs = store.get_many_latest(osu_bids, mods="NM", analyzer_version=ANALYZER_VERSION)

    diffs_baked = 0
    sets_baked = 0
    for s in sets:
        set_hit = False
        for d in s.get("diffs") or []:
            if d.get("m") != 0 or not d.get("id"):
                continue
            rec = recs.get(int(d["id"]))
            if rec is not None:
                bf = pack_bae_filter(rec)
                if bf is not None:
                    d["bf"] = bf
                    diffs_baked += 1
                    set_hit = True
        if set_hit:
            sets_baked += 1

    write_json_gz(list_path, js)
    new_size = list_path.stat().st_size
    return {
        "sets_total": len(sets),
        "sets_with_bf": sets_baked,
        "osu_diffs_total": len(osu_bids),
        "osu_diffs_with_bf": diffs_baked,
        "old_size_kb": round(old_size / 1024, 1),
        "new_size_kb": round(new_size / 1024, 1),
        "delta_kb": round((new_size - old_size) / 1024, 1),
    }


def main():
    stats = bake()
    print(
        f"Baked default_list.json.gz: {stats['sets_with_bf']}/{stats['sets_total']} sets, "
        f"{stats['osu_diffs_with_bf']}/{stats['osu_diffs_total']} osu! diffs | "
        f"{stats['old_size_kb']} KB -> {stats['new_size_kb']} KB ({stats['delta_kb']:+.1f} KB)"
    )


if __name__ == "__main__":
    main()
